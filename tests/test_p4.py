"""验证 P4 的事务恢复、预算边界、并行执行与工作流确认。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from chat_agent.agent import ChatAgent, ExecutionAgent
from chat_agent.experience import Experience
from chat_agent.memory import MemoryStore, SessionBusy
from chat_agent.run_stats import BudgetExceeded
from chat_agent.runtime import Runtime
from chat_agent.task_board import TaskBoard
from chat_agent.web import BrowserApprovals
from test_agent import named_call
from test_decision import dispatch, call


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.store=MemoryStore(self.root/"memory")
        self.session=self.store.create_session(workspace=str(self.root))
        self.board=TaskBoard(self.session,self.root)
        self.bot=ChatAgent("fake",session=self.session)
        self.library=Experience(self.session,self.root)
        for name in ("a","b"):
            (self.root/(name+".txt")).write_text(name+"-2026",encoding="utf8")

    def test_transaction_and_legacy_import(self):
        original=dict(tasks=[],updates=[],version=27)
        self.board.path.write_text(json.dumps(original),encoding="utf8")
        self.board.start("a"*32,"核对两个文件",None)
        def fail(data):
            data["version"]=100
            raise RuntimeError
        with self.assertRaises(RuntimeError):
            self.board.mutate(fail)
        self.assertEqual(self.board.read()["version"],28)
        self.assertEqual(len(self.board.db.events()),1)
        self.assertEqual(json.loads(self.board.path.read_text(encoding="utf8")),original)

    def test_restart_between_archive_and_commit(self):
        original = TaskBoard.progress
        def interrupt(board,**kw):
            if kw.get("turn"):
                raise RuntimeError("模拟落盘后中断")
            return original(board,**kw)
        with patch.object(TaskBoard,"progress",interrupt),patch.object(self.bot,"_completion",
                side_effect=[dispatch(),{"content":"完成"}]),patch.object(ExecutionAgent,"_completion",
                side_effect=[call("read_local_file",path="a.txt"),{"content":"已检查"}]):
            with self.assertRaises(RuntimeError):
                self.bot.reply("查看文件")
        self.assertIn("intent",self.board.read())
        with self.session.turn_lock():
            self.board.reconcile()
            self.board.reconcile()
        self.assertNotIn("intent",self.board.read())
        self.assertEqual(self.board.read()["tasks"][0]["status"],"completed")
        self.assertEqual(self.session.snapshot().last_turn,1)
        self.assertEqual([r["success"] for r in self.library.list()],[1,1])
        self.assertEqual(self.board.db.events()[0]["kind"],"commit")

    def test_dependency_stales_even_on_rephrasing(self):
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"a-2026"}]), \
                patch.object(ExecutionAgent,"_completion",side_effect=[
                    call("read_local_file",path="a.txt"),{"content":"a-2026"}]):
            self.bot.reply("文件 a 的值是什么")
        self.assertFalse(self.board.db.stale(self.root,"fake"))
        (self.root/"a.txt").write_text("已修改",encoding="utf8")
        with patch.object(self.bot,"_completion",return_value={"content":"需核实"}) as main:
            self.bot.reply("目前是多少")
            self.assertNotIn("a-2026",str(main.call_args))
            self.assertIn("已过期",str(main.call_args))
        self.assertIn("a-2026",str(self.session.snapshot()))

    def test_same_turn_edit_keeps_latest_read_version(self):
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"a-2027"}]), \
                patch.object(ExecutionAgent,"_completion",side_effect=[
                    {"tool_calls":[named_call("r1","read_local_file",path="a.txt")]},
                    {"tool_calls":[named_call("e1","edit_code",path="a.txt",old_text="a-2026",new_text="a-2027")]},
                    {"tool_calls":[named_call("r2","read_local_file",path="a.txt",line_count=5)]},
                    {"content":"a-2027"}]) as worker:
            self.bot.reply("文件 a 的值是什么",on_approve=lambda request: True)
        self.assertEqual((self.root/"a.txt").read_text(encoding="utf8"),"a-2027")
        # 轮内先读旧版再编辑并重读，facts 只保留最后一次读取，下一轮不应误判整轮过期。
        self.assertEqual(self.board.db.stale(self.root,"fake"),set())
        with patch.object(self.bot,"_completion",return_value={"content":"需核实"}) as main:
            self.bot.reply("目前是多少")
            self.assertIn("a-2027",str(main.call_args))
            self.assertNotIn("已过期",str(main.call_args))

    def test_parallel_workers_order_and_write_denial(self):
        gate=Barrier(2,timeout=5)
        def worker(bot,messages,emit,tools,max_tokens=None):
            if not bot.scope["parallel"]:
                if messages[-1]["role"]=="user":
                    return call("parallel_read_tasks", objectives=["A","B"])
                return {"content":"已汇总"}
            self.assertNotIn("parallel_read_tasks",[t["function"]["name"] for t in tools])
            self.assertNotIn("edit_code",[t["function"]["name"] for t in tools])
            if messages[-1]["role"]=="user":
                gate.wait()
                if bot.scope["node"]["title"]=="B":
                    return call("run_cli",action="create_empty_file",path="x.md")
                return call("read_local_file",path="a.txt")
            return {"content":"完成"}
        plans=[named_call(k,"dispatch_task",objective=k,parallel_read="yes") for k in ("A","B")]
        with patch.object(self.bot,"_completion",side_effect=[{"tool_calls":plans},dispatch("合并目标"),{"content":"完成"}]), \
                patch.object(ExecutionAgent,"_completion",worker):
            self.bot.reply("并行",on_approve=lambda _:self.fail("只读任务不能申请写权限"))
        plan=self.board.read()["tasks"][0]["plan"]
        self.assertEqual([p["objective"] for p in plan],["合并目标","A","B"])
        self.assertEqual([p["status"] for p in plan[1:]],["completed","partial"])
        self.assertFalse((self.root/"x.md").exists())

    def test_request_budget_pauses(self):
        self.bot.limits={"requests":1}
        with patch.object(self.bot,"_completion",return_value=dispatch()), \
                patch.object(ExecutionAgent,"_completion") as worker:
            with self.assertRaises(BudgetExceeded):
                self.bot.reply("读文件")
            worker.assert_not_called()
        self.assertEqual(self.board.read()["tasks"][0]["status"],"paused")

    def test_workflow_is_confirmed_and_scoped(self):
        names = ["a.txt","b.txt"]
        calls=[named_call(n,"read_local_file",path=n) for n in names]
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"完成"}]), \
                patch.object(ExecutionAgent,"_completion",side_effect=[{"tool_calls":calls},{"content":"核对完毕"}]):
            self.bot.reply("核对资料")
        flow=self.library.workflows()[0]
        self.assertIsNone(self.library.replay("核对资料"))
        self.library.vote(flow["id"],True)
        self.assertIsNone(self.library.replay("别的任务"))
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"完成"}]), \
                patch.object(ExecutionAgent,"_completion",return_value={"content":"核对完毕"}) as worker:
            self.bot.reply("核对资料")
        self.assertEqual(worker.call_count,1)
        self.assertIn("a-2026",str(worker.call_args))
        self.library.vote(flow["id"],False)
        self.assertIsNone(self.library.replay("核对资料"))

    def test_detach_does_not_block_another_session(self):
        second=self.store.create_session()
        release=Event()
        class Sample:
            def __init__(self,*args,**kw):
                pass
            def reply(self,text,**kwargs):
                if text=="first":
                    release.wait(5)
                return text
        server=SimpleNamespace(agent_factory=Sample,store=self.store,api_key="",model="",approvals=BrowserApprovals())
        runtime=Runtime(server)
        self.addCleanup(runtime.close)
        self.addCleanup(release.set)
        first=runtime.submit(self.session.id,"first")
        first.detached.set()
        with self.assertRaises(SessionBusy):
            runtime.submit(self.session.id,"duplicate")
        other=runtime.submit(second.id,"second")
        self.assertTrue(other.closed.wait(3))
        self.assertTrue(runtime.view(self.session.id)["running"])
        self.assertEqual(list(other.stream())[-1]["text"],"second")
        release.set()
        self.assertTrue(first.closed.wait(3))

    def test_running_without_commit_paused_on_restart(self):
        self.board.start("b"*32,"待办",None)
        self.board.progress(plan={"objective":"读取文件"},node="a")
        reopened=TaskBoard(self.session,self.root)
        with self.session.turn_lock():
            self.assertEqual(reopened.select("继续")["status"],"paused")
            reopened.reconcile()
        self.assertEqual(reopened.db.events()[0]["kind"],"interrupted")
        self.assertEqual(len(reopened.db.events()),3)
        self.assertEqual(reopened.read()["tasks"][0]["plan"][0]["status"],"interrupted")

    def test_review_requires_consent(self):
        observations=[([dict(name="read_local_file",status="ok")],dict(status="completed"))]
        for n in range(3):
            self.library.learn(str(n),observations,review=True,corrected=True)
        item=next(r for r in self.library.list() if r.get("review"))
        self.assertEqual(item["status"],"candidate")
        self.assertEqual(self.library.preload("核对文件"),["files"])
        self.assertNotIn(item["lesson"],self.library.hints("decision","文件"))
        self.library.edit(dict(id=item["id"],action="confirm"))
        self.assertIn(item["lesson"],self.library.hints("decision","文件"))

    def test_readonly_serial_fallback(self):
        plan=named_call("A","dispatch_task",objective="A")
        with patch.object(self.bot,"_completion",side_effect=[{"tool_calls":[plan]},{"content":"完成"}]), \
                patch.object(ExecutionAgent,"_completion",side_effect=[
                    call("run_cli",action="create_empty_file",path="x.md"),{"content":"拒绝"}]):
            self.bot.reply("只读核对",on_approve=lambda _:self.fail("只读任务不能申请写权限"))
        self.assertFalse((self.root/"x.md").exists())
