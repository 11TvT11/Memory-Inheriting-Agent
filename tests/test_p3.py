"""覆盖动态工具、分层经验、指正队列和任务恢复边界。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_agent.agent import ChatAgent, ExecutionAgent, ChatError, BASE_TOOLS, GOAL_TOOL
from chat_agent.capabilities import Catalog, INDEX, receipt
from chat_agent.evidence import SEARCH
from chat_agent.experience import Experience
from chat_agent.memory import MemoryStore, MemoryError
from chat_agent.task_board import TaskBoard
from test_decision import call, dispatch


class PhaseThreeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.session = MemoryStore(self.root/"memory").create_session(workspace=str(self.root))
        self.board = TaskBoard(self.session,self.root)
        self.bot = ChatAgent("test-key",session=self.session)
        self.library = Experience(self.session,self.root)
        (self.root/"note.txt").write_text("原文",encoding="utf8")

    def test_catalog_is_local_and_complete(self):
        schemas = [*BASE_TOOLS,GOAL_TOOL,SEARCH]
        self.assertEqual(set(INDEX),{s["function"]["name"] for s in schemas})
        catalog = Catalog(schemas)
        self.assertEqual(len(catalog.visible()),1)
        for bad in ([], ["missing"],[{}],"files"):
            self.assertIn("error",catalog.load({"arguments":json.dumps({"groups":bad})}))
        catalog.load({"arguments":json.dumps({"groups":["skills","files"]})})
        names = {s["function"]["name"] for s in catalog.visible()}
        self.assertTrue({"read_local_skill","read_local_file"}<=names)
        self.assertNotIn("run_paper_cut",names)
        self.assertEqual(len(Catalog(schemas).visible()),1)

    def test_load_then_read_and_queue(self):
        def worker(messages,emit,tools,max_tokens=None):
            names = [s["function"]["name"] for s in tools]
            if messages[-1]["role"]=="user":
                self.assertEqual(names,["load_tool_group","parallel_read_tasks"])
                return call("load_tool_group",groups=["files"])
            if len([m for m in messages if m["role"]=="tool"])==1:
                self.assertIn("read_local_file",names)
                result = call("read_local_file",path="note.txt")
                result["tool_calls"][0]["id"]="read"
                return result
            state = self.board.read()
            for note in ("列来源","只用中文"):
                state = self.board.update(dict(task=state["tasks"][-1]["id"],kind="note",
                                               version=state["version"],text=note))
            return {"content":"已查看"}
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"已核对"}]) as main, \
                patch.object(ExecutionAgent,"_completion",side_effect=worker):
            self.bot.reply("检查文件")
            prompt = str(main.call_args.args[0])
            self.assertLess(prompt.index("列来源"),prompt.index("只用中文"))
            self.assertNotIn("load_tool_group",prompt)
        self.assertTrue(all(u["applied"] for u in self.board.read()["updates"]))
        self.assertIn("列来源",str(self.session.snapshot()))

    def test_unrelated_chat_does_not_recover(self):
        with patch.object(self.bot,"_completion",return_value=dispatch()), \
                patch.object(ExecutionAgent,"_completion",side_effect=ChatError("意外中止")):
            with self.assertRaises(ChatError):
                self.bot.reply("检查文件")
        task = self.board.read()["tasks"][0]
        path = self.session.path/"executions"/(task["id"]+".pending")
        with patch.object(self.bot,"_completion",return_value={"content":"你好"}):
            self.bot.reply("你好")
        self.assertTrue(path.exists())
        self.assertEqual(self.board.read()["tasks"][0]["status"],"failed")
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"已完成"}]), \
                patch.object(ExecutionAgent,"_completion",return_value={"content":"核对过了"}) as worker:
            self.bot.reply("继续任务 #"+task["id"])
            self.assertIn("中断检查点",str(worker.call_args))
        self.assertFalse(path.exists())

    def test_correction_and_stale_version(self):
        self.board.start("a"*32,"检查文件",None)
        note = dict(task=self.board.task,kind="note",version=1,text="不要修改文件")
        self.board.update(note)
        with self.assertRaises(MemoryError):
            self.board.update(note)
        self.assertEqual(self.board.read()["tasks"][0]["status"],"paused")
        with patch.object(self.bot,"_completion",return_value={"content":"好的"}) as main:
            self.bot.reply("继续")
            self.assertIn("不要修改文件",str(main.call_args))
        self.assertEqual(self.board.changes(),[])

    def test_receipt_requires_real_file(self):
        result = dict(status="created",path="note.txt")
        self.assertIsNone(receipt("read_local_file",result,self.root))
        self.assertEqual(receipt("edit_code",result,self.root)["bytes"],6)
        self.assertIsNone(receipt("edit_code",dict(result,path="missing.txt"),self.root))

    def test_experience_boundaries_and_management(self):
        def learn(i,ok=True):
            event = dict(name="read_local_file",status="ok" if ok else "error",target="私人路径")
            self.library.learn(str(i),[([event],dict(status="completed"))])
        learn(1)
        learn(1)
        self.assertEqual(self.library.hints("execution","文件"),[])
        learn(2)
        learn(3)
        self.assertNotIn("私人路径",str(self.library.list()))
        self.assertIn("read_local_file",str(self.library.hints("execution","文件")))
        self.assertNotIn("read_local_file",str(self.library.hints("decision","文件")))
        self.assertEqual(Experience(self.session,self.root/"other").list(),[])
        learn(4,False)
        learn(5,False)
        self.assertEqual(self.library.hints("execution","文件"),[])
        self.library.edit(dict(id="decision-files",action="edit",text="列出核实范围"))
        self.assertEqual(self.library.hints("decision","文件"),["列出核实范围"])
        with patch("chat_agent.experience.time",return_value=9999999999):
            self.assertFalse(self.library.hints("decision","文件"))
        self.library.edit(dict(id="decision-files",action="disable"))
        self.assertFalse(self.library.hints("decision","文件"))
        self.library.edit(dict(id="decision-files",action="delete"))
        self.assertEqual(len(self.library.list()),1)

    def test_repeat_read_does_not_use_old_answer(self):
        from chat_agent.decision import repeat_read
        question = "读取当前工作区 note.txt"
        self.session.save_turn(0,[dict(role="user",content=question),dict(role="assistant",content="OLD-876")])
        self.assertFalse(repeat_read("不要读取文件",self.session.snapshot().turns))
        with patch.object(self.bot,"_completion",return_value={"content":"新结果"}), \
                patch.object(ExecutionAgent,"_completion",side_effect=[
                    call("read_local_file",path="note.txt"),{"content":"新结果"}]) as worker:
            self.bot.reply(question)
            self.assertNotIn("OLD-876",str(worker.call_args))
            self.assertEqual(worker.call_count,2)

    def test_old_unknown_checkpoint_remains_pending(self):
        directory = self.session.path/"executions"
        directory.mkdir(exist_ok=True)
        path = directory/("a"*32+".pending")
        path.write_text(json.dumps({"workspace":str(self.root),"steps":[
            dict(name="edit_code",target="note.txt",status="unknown")]}),encoding="utf8")
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"无法确认"}]), \
                patch.object(ExecutionAgent,"_completion",return_value={"content":"已核对"}):
            self.bot.reply("继续")
        self.assertTrue(path.exists())
        self.assertEqual(self.board.read()["tasks"][0]["status"],"partial")

    def test_recovery_requires_reading_the_interrupted_edit_target(self):
        directory = self.session.path/"executions"
        directory.mkdir(exist_ok=True)
        path = directory/("b"*32+".pending")
        path.write_text(json.dumps({"workspace":str(self.root),"steps":[
            dict(name="edit_code",target="note.txt",status="unknown")]}),encoding="utf8")
        (self.root/"other.txt").write_text("无关文件",encoding="utf8")
        for filename, pending in (("other.txt",True),("note.txt",False)):
            with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"已核对"}]), \
                    patch.object(ExecutionAgent,"_completion",side_effect=[
                        call("read_local_file",path=filename),{"content":"读取完毕"}]):
                self.bot.reply("继续")
            self.assertEqual(path.exists(),pending)
            self.assertEqual(self.board.read()["tasks"][0]["status"],"partial" if pending else "completed")

    def test_pause_during_approval_prevents_write(self):
        def pause(request):
            state = self.board.read()
            self.board.update(dict(task=state["tasks"][-1]["id"],version=state["version"],
                                   kind="adjust",text="先暂停"))
            return True
        with patch.object(self.bot,"_completion",return_value=dispatch()), \
                patch.object(ExecutionAgent,"_completion",return_value=call("run_cli",
                    action="create_empty_file",path="draft.md")):
            with self.assertRaises(ChatError):
                self.bot.reply("创建 draft.md",on_approve=pause)
        self.assertFalse((self.root/"draft.md").exists())
        self.assertEqual(self.board.read()["tasks"][0]["status"],"paused")
