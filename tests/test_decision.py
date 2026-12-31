"""分层运行时的协议、隔离、回查和故障恢复测试。"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from chat_agent.agent import ChatAgent, ExecutionAgent, ChatError
from chat_agent.decision import DECISION, TaskTree, contract
from chat_agent import prompts
from chat_agent.memory import MemoryStore
from chat_agent.web import read_transcript
from chat_agent.safe_tools import Approval
from chat_agent.evidence import search, validity
from test_agent import named_call


def dispatch(name="检查文件", key="d"):
    return {"tool_calls":[named_call(key,"dispatch_task",objective=name)]}


def call(name, **args):
    return {"tool_calls":[named_call("same_id",name,**args)]}


class DecisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.session = MemoryStore(self.root/"memory").create_session(workspace=str(self.root))
        self.bot = ChatAgent("test-key",session=self.session)
        self.file = self.root/"note.txt"
        self.file.write_text("执行层私有材料"*10,encoding="utf8")

    def test_retry_failed_creation_rechecks_directory_and_needs_new_approval(self):
        question = "做一个猫猫骑车"
        with patch.object(self.bot,"_completion",side_effect=[dispatch("制作页面"),dict(content="旧失败")]), patch.object(
                ExecutionAgent,"_completion",side_effect=[call("write_code",path="cat/index.html",content="test"),
                                                           dict(content="无法写入")]):
            self.bot.reply(question,on_approve=lambda req:self.fail("目录不存在时不能提交审批"))
        self.assertEqual(self.session.snapshot().retry_workspace,str(self.root))
        self.assertEqual(self.session.snapshot().retry_path,"cat/index.html")
        # 过去的空转轮次不能掩盖此前真实的写入失败。
        self.session.save_turn(1,[dict(role="user",content=question),dict(role="assistant",content="旧失败",
            workspace=str(self.root),task=dict(status="partial",observations=[
                ([dict(name="run_cli",status="ok"),dict(name="read_local_skill",status="ok")],{})]))],None)
        self.assertEqual(self.session.snapshot().retry_path,"cat/index.html")
        approvals = []
        with patch.object(self.bot,"_completion",return_value=dict(content="完成")) as main, patch.object(
                ExecutionAgent,"_completion",side_effect=[
                    call("run_cli",action="make_directory",path="cat"),
                    dict(tool_calls=[named_call("file","write_code",path="cat/index.html",content="test")]),
                    dict(content="完成")]) as worker:
            self.bot.reply(question,on_approve=lambda req: approvals.append(req.action) is None)
        self.assertNotIn("旧失败",str(worker.call_args_list[0].args[0]))
        self.assertIn("list_directory",str(worker.call_args_list[0].args[0]))
        self.assertEqual(approvals,["make_directory","write_code"])
        self.assertEqual((self.root/"cat/index.html").read_text(),"test")
        self.assertEqual(main.call_count,1)
        self.assertFalse(self.session.snapshot().retry_workspace)

    def test_tree_and_isolated_workers_with_same_call_id(self):
        events, contexts = [], []
        def worker(bot,messages,emit,tools,max_tokens=None):
            self.assertNotIn("dispatch_task",[t["function"]["name"] for t in tools])
            if not bot.scope["parallel"]:
                if messages[-1]["role"]=="user":
                    return call("parallel_read_tasks", objectives=["A","B"])
                return {"content":"已汇总"}
            self.assertNotIn("parallel_read_tasks",[t["function"]["name"] for t in tools])
            contexts.append(bot)
            if messages[-1]["role"]=="user":
                return call("read_local_file",path="note.txt")
            return {"content":"已核对"}
        with patch.object(ExecutionAgent,"_completion",worker),patch.object(
                self.bot,"_completion",side_effect=[dispatch(),
                                                    {"content":"完成"},{"content":"继续"}]) as main:
            self.bot.reply("查文件",on_tree=events.append)
            self.bot.reply("下一步")
        self.assertEqual(len(set(contexts)),2)
        for i,request in enumerate(main.call_args_list):
            self.assertNotIn("执行层私有材料",str(request))
            self.assertNotIn("read_local_file",str(request))
            self.assertNotIn("SKILL.md",str(request))
            self.assertEqual([t["function"]["name"] for t in request.args[2]],[] if i==1 else ["dispatch_task"])
        data = json.loads((self.session.raw/"00000001.json").read_text(encoding="utf8"))
        ids = [m["tool_call_id"] for m in data if m["role"]=="tool"]
        self.assertEqual(len(set(ids)),3)
        self.assertEqual(len(data[-1]["task"]["reports"]),1)
        self.assertEqual(events[-1]["status"],"completed")
        tree = read_transcript(self.session)[0][1]["tree"]
        self.assertEqual([n["depth"] for n in tree if n["kind"]=="worker"],[2,3,3])
        self.assertNotIn("执行层私有材料",str(tree))
        self.assertNotIn("执行层私有材料",str(self.session.snapshot()))

    def test_complete_marker_never_leaks_into_answer_or_history(self):
        with patch.object(self.bot,"_completion",return_value={"content":"[[complete]] 已完成"}):
            answer = self.bot.reply("普通问题")
        self.assertEqual(answer,"已完成")
        raw = json.loads((self.session.raw/"00000001.json").read_text(encoding="utf8"))
        self.assertNotIn("[[complete]]",raw[-1]["content"])

    def test_dispatch_prompt_scope_is_one_user_message(self):
        self.assertIn("每条用户消息最多调用一次 dispatch_task", DECISION)
        self.assertIn("用户下一条消息补充条件", DECISION)
        self.assertIn("不是对整个长期目标的派遣次数限制", DECISION)
        self.assertIn("旧回答里的计划、推测或未核实说法不能当作后来已发生的进展", DECISION)
        self.assertIn("不等用户提醒", DECISION)
        self.assertNotIn("每个用户目标最多调用一次", DECISION)

    def test_core_prompt_checks_facts_before_asking_and_before_delivery(self):
        self.assertIn("先自行查证事实和缺失项", prompts.CORE)
        self.assertIn("只暂停需用户决定的问题", prompts.CORE)
        self.assertIn("工具成功、目录存在不等于完成", prompts.CORE)
        self.assertIn("不重复相同失败调用", prompts.CORE)

    def test_stale_file_and_history_search(self):
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"完成"},{"content":"已变化"}]), \
                patch.object(ExecutionAgent,"_completion",side_effect=[
                    call("read_local_file",path="note.txt"),{"content":"查看完毕"},{"content":"文件已变化"}]) as worker:
            self.bot.reply("读取文件")
            self.file.write_text("新材料",encoding="utf8")
            self.bot.reply("请回查历史“执行层私有材料”")
            result = json.loads(worker.call_args.args[0][-1]["content"])
            self.assertEqual(result["hits"][0]["validity"],"stale")
            self.assertNotIn("执行层私有材料",str(result))

    def test_history_pages_resume_at_unread_turn(self):
        store = SimpleNamespace(session=self.session, number=3, workspace=str(self.root), secret="test-key")
        with patch.object(self.bot, "_completion", return_value={"content": "完成"}):
            self.bot.reply("代号甲")
            self.bot.reply("代号乙")
        limit = max(path.stat().st_size for path in self.session.raw.glob("*.json"))
        with patch("chat_agent.evidence.SEARCH_BYTE_LIMIT", limit):
            first = search(store, {"query": "代号"}, [])
            self.assertEqual([h["turn"] for h in first["hits"]], [2])
            self.assertEqual(first["before"], 2)
            second = search(store, {"query": "代号", "before": first["before"]}, [])
            self.assertEqual([h["turn"] for h in second["hits"]], [1])
            self.assertIsNone(second["before"])

    def test_history_pages_skip_current_hits_on_resume(self):
        store = SimpleNamespace(session=self.session, number=2, workspace=str(self.root), secret="test-key")
        with patch.object(self.bot, "_completion", return_value={"content": "完成"}):
            self.bot.reply("代号甲")
        previous = [{"role": "assistant", "content": "代号乙"}] * 12
        first = search(store, {"query": "代号"}, previous)
        self.assertEqual(first["before"], 2)
        second = search(store, {"query": "代号", "before": first["before"]}, previous)
        self.assertEqual([h["turn"] for h in second["hits"]], [1])

    def test_reject_direct_execution_and_depth_four(self):
        tree = TaskTree("",None)
        child = tree.start(tree.root,"子任务","worker")
        leaf = tree.start(child,"摘要","analysis")
        with self.assertRaises(ChatError):
            tree.start(leaf,"禁止","worker")
        with self.assertRaises(ChatError):
            contract(named_call("x","dispatch_task",objective="分析",approve=True))
        with patch.object(self.bot,"_completion",return_value=call("edit_code",path="note.txt")), \
                patch.object(ExecutionAgent,"_run_tool") as run:
            with self.assertRaises(ChatError):
                self.bot.reply("不能越权")
            run.assert_not_called()

    def test_worker_failure_checkpoint_and_no_replay(self):
        with patch.object(self.bot,"_completion",return_value=dispatch()), \
                patch.object(ExecutionAgent,"_completion",side_effect=[call("read_local_file",path="note.txt"),
                                                                      ChatError("模拟中断")]):
            with self.assertRaises(ChatError):
                self.bot.reply("检查")
        self.assertTrue(list((self.session.path/"executions").glob("*.pending")))
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"完成"}]), \
                patch.object(ExecutionAgent,"_completion",return_value={"content":"核对完毕"}) as worker:
            self.bot.reply("继续")
            self.assertIn("中断检查点",str(worker.call_args))
        self.assertFalse(list((self.session.path/"executions").glob("*.pending")))

    def test_full_main_dialogue_and_worker_only_search(self):
        for i in range(8):
            self.session.save_turn(i,[dict(role="user",content="凭证代号灰山732" if not i else "常规问答"),
                                      dict(role="assistant",content="确认")])
        with patch.object(self.bot,"_completion",return_value={"content":"灰山732"}) as main, \
                patch.object(ExecutionAgent,"_completion",return_value={"content":"灰山732"}) as worker:
            self.bot.reply("请回查历史中的“凭证代号”，仅返回代号，不要解释。")
            self.assertIn("凭证代号灰山732",str(worker.call_args))
            self.assertIn("凭证代号灰山732",str(main.call_args))
            self.assertNotIn("hits",str(main.call_args))
            self.assertNotIn("search_history",str(main.call_args))
            self.assertEqual(main.call_count,1)

    def test_compiled_history_retains_summary_preferences_and_all_dialogue(self):
        for i in range(10):
            self.session.save_turn(i,[dict(role="user",content=f"第{i}轮"),dict(role="assistant",
                content=None,tool_calls=[named_call(str(i),"read_local_file",path="private.txt")]),
                dict(role="tool",tool_call_id=str(i),content="旧工具材料不进入主记忆"),
                dict(role="assistant",content=f"第{i}项决定")],goal="代码注释使用中文")
        self.session.compact(self.session.snapshot(),2,lambda *_:"长期决定：保留测试")
        with patch.object(self.bot,"_completion",return_value={"content":"收到"}) as main:
            self.bot.reply("继续")
        messages = str(main.call_args.args[0])
        self.assertIn("长期决定：保留测试",messages)
        self.assertIn("代码注释使用中文",messages)
        for i in range(2,10):
            self.assertIn(f"第{i}项决定",messages)
        self.assertNotIn("旧工具材料",messages)
        self.assertNotIn("read_local_file",messages)
        self.assertNotIn("save_session_goal",messages)

    def test_missing_capability_has_no_implicit_success(self):
        answer = json.dumps(dict(status="unsupported",summary="缺少下载能力"))
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"无法执行"}]) as main, \
                patch.object(ExecutionAgent,"_completion",return_value={"content":answer}):
            self.bot.reply("下载图片")
            self.assertEqual(json.loads(main.call_args.args[0][-1]["content"])["status"],"unsupported")

    def test_denial_stops_next_dispatch_and_survives_reopen(self):
        def deny(*args,approve,**kwargs):
            self.assertFalse(approve(Approval("edit_code","note.txt","写入")))
            return dict(status="denied",message="未授权")
        with patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"未执行"}]) as main, \
                patch.object(ExecutionAgent,"_completion",side_effect=[
                    call("edit_code",path="note.txt",new_text="test"),{"content":"已取消"}]), \
                patch("chat_agent.tool_registry.edit_code",side_effect=deny):
            self.bot.reply("修改 note.txt",on_approve=lambda _:False)
        self.assertEqual(main.call_args.args[2],[])
        self.assertEqual(json.loads(main.call_args.args[0][-1]["content"])["status"],"blocked")
        nodes = read_transcript(self.session)[0][-1]["tree"]
        self.assertTrue(any(n["kind"]=="approval" and n["status"]=="skipped" for n in nodes))
        self.assertIn("执行层私有材料",self.file.read_text(encoding="utf8"))

    def test_third_level_has_no_tools_and_remote_evidence_expires(self):
        data = {"excerpt":"网页资料"*1700}
        with patch("chat_agent.tool_registry.read_web_page",return_value=data), \
                patch.object(self.bot,"_completion",side_effect=[dispatch(),{"content":"完成"}]) as main, \
                patch.object(ExecutionAgent,"_completion",side_effect=[
                    call("read_web_page",url="https://example.org"),
                    {"content":json.dumps(dict(summary="已整理",facts=[],gaps=[],evidence=["网页资料"]))},
                    {"content":"已核对"}]) as worker:
            self.bot.reply("查询网页")
        self.assertEqual(worker.call_args_list[1].args[2],[])
        self.assertNotIn("网页资料",str(main.call_args))
        archive = json.loads((self.session.raw/"00000001.json").read_text(encoding="utf8"))
        item = next(m for m in archive if m["role"]=="tool")
        self.assertTrue(any(n["kind"]=="analysis" and n["depth"]==3 for n in archive[-1]["task"]["tree"]))
        with patch("chat_agent.evidence.time",return_value=item["observed_at"]+3601):
            self.assertEqual(validity(item,None),"expired")

    def test_delivery_bypasses_main_history(self):
        original = self.file.read_text(encoding="utf8")
        def respond(messages,*_):
            if messages[-1]["role"]=="user":
                return dispatch()
            report = json.loads(messages[-1]["content"])
            return {"content":"[[deliver:"+report["task_id"]+"]]"}
        with patch.object(self.bot,"_completion",side_effect=respond) as main, \
                patch.object(ExecutionAgent,"_completion",side_effect=[
                    call("read_local_file",path="note.txt"),{"content":original}]):
            self.assertEqual(self.bot.reply("原样交付"),original)
        self.assertNotIn(original,str(main.call_args))
        self.assertNotIn(original,str(self.session.snapshot()))
        self.assertEqual(read_transcript(self.session)[0][-1]["content"],original)
