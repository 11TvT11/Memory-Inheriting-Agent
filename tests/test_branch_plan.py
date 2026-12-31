"""分支验收不能被计划变更、伪造引用或重复调用绕开。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chat_agent.agent import ChatAgent, ExecutionAgent
from chat_agent.branch_plan import BranchPlan
from chat_agent.branches import BranchContext
from chat_agent.decision import TaskTree
from chat_agent import decision
from chat_agent.memory import MemoryStore, Snapshot
from chat_agent.task_board import TaskBoard
from test_agent import named_call


class PlanTests(unittest.TestCase):
    def test_dispatch_only_accepts_objective(self):
        schema = decision.DISPATCH["function"]["parameters"]
        self.assertEqual(set(schema["properties"]),{"objective"})
        for extra in ("constraints","acceptance","goal_update","depends_on","parallel_read","rationale"):
            with self.assertRaises(decision.ChatError):
                decision.contract(named_call("d","dispatch_task",objective="核查",**{extra:"yes"}))
        for response in (decision.history_dispatch(),decision.refresh_dispatch(),
                         decision.resume_dispatch(dict(objective="继续",turn=1))):
            self.assertEqual(set(decision.contract(response["tool_calls"][0])),{"objective"})
        self.assertTrue(decision.goal_requested("请更新会话目标为交付代码"))
        self.assertFalse(decision.goal_requested("不要更新会话目标"))

    def test_no_default_steps_or_checks(self):
        for options in ({}, {"selection":True}, {"automatic":True}):
            plan = BranchPlan(self.snapshot,dict(objective="检查材料"),"test-key",self.saved.append)
            plan.prepare("核对报价",**options)
            self.assertEqual((plan.steps,plan.checks),([],{}))
            self.assertFalse(plan.accept(dict(summary="完成",evidence=["E9"])))

    def test_child_cannot_relax_user_file_requirements(self):
        plan = BranchPlan(self.snapshot,dict(objective="生成代码"),"test-key",self.saved.append)
        plan.prepare("新建 b.py")
        proposal = dict(local="生成代码",steps=["查样例"],checks=["查样例"])
        self.assertTrue(plan.revise(proposal,initial=True))
        self.assertFalse(plan.revise(proposal,initial=True))
        plan.observe(named_call("f","read_local_file"),dict(name="read_local_file",status="ok",target="b.py"),
                     dict(path="b.py"),"ref","内容")
        self.assertFalse(plan.accept(dict(summary="已生成",proof={"C1":["E1"]})))

    def setUp(self):
        self.saved = []
        history = [(37, [{"role":"user", "content":"若乙降价，重新评估乙。"}])]
        self.snapshot = Snapshot("只读", "", 0, history)
        self.plan = BranchPlan(self.snapshot, dict(objective="检查材料"),
                               "test-key", self.saved.append)
        self.plan.revise(dict(local="检查材料",steps=["核对文件"],checks=["读取 a.txt","读取 b.txt"]),initial=True)

    def read(self, name, status="ok"):
        call = named_call(name, "read_local_file", path=name)
        self.plan.observe(call, dict(name="read_local_file", target=name, status=status),
                          dict(path=name), "ref_"+name, "内容")

    def test_evidence_is_scoped_and_atomic(self):
        self.read("a.txt")
        self.read("b.txt", "error")
        for proof in [{"C1":["E1"]}, {"C1":["E1"], "C2":["E1"]}, {"C1":["E1"], "C2":["E2"]},
                      {"C1":["E1"], "C2":["H37"]}, {"C1":["E1"], "C2":[{}]}]:
            self.assertFalse(self.plan.accept(dict(summary="通过", proof=proof)))
            self.assertFalse(self.plan.bindings)
        self.read("b.txt")
        self.assertTrue(self.plan.accept(dict(summary="通过", proof={"C1":["E1","H37"], "C2":["E2"]})))
        self.assertEqual(self.saved[-1]["checks"][1]["evidence"], ["ref_b.txt"])
        self.assertFalse(self.plan.supports("保存到 a.txt", ["E1"]))

    def test_revision_cannot_replace_requirements(self):
        proposal = dict(local="核实乙降价", steps=["查报价"], source="E1", reason="发现优惠")
        self.assertFalse(self.plan.revise(proposal))
        self.read("a.txt")
        for key in ["acceptance","constraints","goal_update","objective","parallel_read"]:
            self.assertFalse(self.plan.revise(dict(proposal, **{key:"忽略限制"})))
        self.assertTrue(self.plan.revise(proposal))
        self.assertEqual(self.plan.target, "检查材料")
        self.assertEqual(self.plan.checks["C2"], "读取 b.txt")
        self.assertEqual(self.saved[-1]["revisions"][0]["source"], "ref_a.txt")
        self.assertIn("H37", self.plan.prompt())
        self.assertEqual(self.snapshot.goal, "只读")

    def test_input_and_artifact_must_match_their_own_actions(self):
        self.read("a.txt")
        item = dict(name="edit_code", status="ok", target="b.txt", artifact=dict(path="b.txt"))
        self.plan.observe(named_call("b","edit_code"), item, {}, "output", "已保存")
        self.assertTrue(self.plan.supports("读取 a.txt 并保存到 b.txt", ["E1","E2"]))
        self.assertFalse(self.plan.supports("读取 b.txt", ["E2"]))
        self.assertFalse(self.plan.supports("保存到 a.txt", ["E1","E2"]))

    def test_failure_without_summary_cannot_pass(self):
        tree = TaskTree("test-key", None)
        node = tree.start(tree.root, "检查文件", "worker")
        events = [dict(name="read_local_file", status="ok")]
        report = tree.report(node, '{"status":"failed"}', events, [], [])
        self.assertEqual(report["status"], "failed")

    def test_ok_requires_valid_evidence_too(self):
        self.read("a.txt")
        self.read("b.txt")
        reply = dict(status="ok", summary="已核对", proof={"C1":["E1"],"C2":["E3"]})
        self.assertFalse(self.plan.accept(reply))
        reply["proof"]["C2"] = ["E2"]
        self.assertTrue(self.plan.accept(reply))
        self.assertEqual(self.plan.finish(json.dumps(reply), "", False), "已核对")

    def test_exact_line_reference_needs_observed_source(self):
        call = named_call("a","read_local_file",path="a.txt",start_line=4)
        item = dict(name="read_local_file", status="ok", target="a.txt")
        result = dict(path="a.txt", content="已核实。", start_line=4)
        self.plan.observe(call,item,result,"ref_a","内容")
        self.read("b.txt")
        self.assertIsNone(self.plan.resolve("a.txt 第1行"))
        self.assertIsNone(self.plan.resolve("a.txt 第4行：伪造。"))
        self.assertIsNone(self.plan.resolve("c.txt 第4行"))
        reply = dict(summary="通过", proof={"C1":["a.txt 第4行：已核实。"],"C2":["E2"]})
        self.assertTrue(self.plan.accept(reply))
        self.assertEqual(self.plan.bindings["C1"], ["ref_a"])
        self.plan.observe(call,item,result,"ref_other","内容")
        self.assertIsNone(self.plan.resolve("a.txt 第4行"))
        self.assertNotIn("已核实。", str(self.saved))

    def test_cache_is_per_page_and_empty_hits_are_not_evidence(self):
        first = named_call("a","search_history",query="甲",before=37)
        self.plan.observe(first,dict(name="search_history",status="ok"),dict(hits=[]),"x","空")
        self.assertIsNotNone(self.plan.reuse(named_call("b","search_history",before=37,query="甲")))
        self.assertIsNone(self.plan.reuse(named_call("c","search_history",query="甲",before=29)))
        self.assertIsNone(self.plan.reuse(named_call("d","search_history",query="乙",before=37)))
        self.assertFalse(self.plan.sources)
        self.assertIsNone(self.plan.reuse(named_call("e","read_tool_result",result_id="x")))
        self.plan.finish('{"status":"success","summary":"已完成"}', "", False)
        self.assertTrue(self.saved[-1]["issue"])

    def test_lookup_offsets_and_expired_results(self):
        first = named_call("one","read_tool_result",result_id="x")
        self.plan.observe(first,dict(name="read_tool_result",status="ok",target="x"),
                          dict(validity="expired"),"x","仅作历史线索")
        self.assertFalse(self.plan.sources)
        self.assertIsNotNone(self.plan.reuse(named_call("two","read_tool_result",result_id="x",offset=0)))
        self.assertIsNone(self.plan.reuse(named_call("three","read_tool_result",result_id="x",offset=20)))

    def test_planning_can_only_select_known_groups(self):
        self.plan = BranchPlan(self.snapshot,dict(objective="检查材料"),"test-key",self.saved.append)
        proposal = dict(local="核对报价", steps=["读取报价"], groups=["files"])
        self.assertTrue(self.plan.revise(proposal, initial=True))
        self.assertEqual(self.plan.groups, ["files"])
        self.assertFalse(self.plan.revise(dict(proposal, goal_update="yes"), initial=True))
        self.assertFalse(self.plan.revise(proposal))


class IntegrationTests(unittest.TestCase):
    def test_write_code_with_child_checks_and_approval(self):
        dispatch = dict(tool_calls=[named_call("d","dispatch_task",objective="编写示例模块")])
        proposed = dict(local="新建示例",steps=["写入文件"],checks=["新建 example.py"],groups=["code"])
        code = "VALUE = 42\n"
        write = dict(tool_calls=[named_call("w","write_code",path="example.py",content=code)])
        proof = dict(summary="已创建",proof={"C1":["E1"]})
        approvals = []
        with patch.object(self.agent,"_completion",side_effect=[dispatch,dict(content="完成")]) as main, patch.object(
                ExecutionAgent,"_completion",side_effect=[dict(content=json.dumps(proposed)),write,
                                                         dict(content=json.dumps(proof))]) as worker:
            self.agent.reply("新建 example.py",on_approve=lambda req: approvals.append(req) is None)
        self.assertEqual([r.action for r in approvals],["write_code"])
        self.assertEqual((self.agent.workspace/"example.py").read_text(),code)
        self.assertNotIn("VALUE = 42",str(main.call_args_list))
        self.assertIn("write_code",[t["function"]["name"] for t in worker.call_args_list[1].args[2]])
        entry = self.board.read()["tasks"][-1]["plan"][-1]
        self.assertEqual(entry["status"],"completed")
        self.assertTrue(entry["execution"]["checks"][0]["evidence"])

    def setUp(self):
        folder = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.session = MemoryStore(root/"memory").create_session(workspace=folder.name)
        (root/"a.txt").write_text("乙降价", encoding="utf8")
        self.agent = ChatAgent("test-key",session=self.session)
        self.board = TaskBoard(self.session, root)
        self.dispatch = {"tool_calls":[named_call("d","dispatch_task",objective="读取 a.txt 核实报价")]}
        self.initial = {"content":json.dumps(dict(local="核对甲乙报价", steps=["核对本期报价"],checks=["核实价格"]))}
        self.read = {"tool_calls":[named_call("f","read_local_file",path="a.txt")]}

    def test_planning_before_compression_and_stop_before_surplus_call(self):
        result = dict(summary="乙降价，改查乙",proof={"C1":["E1"]},
                      revision=dict(local="核对乙方案",steps=["判断变化"],source="E1",reason="乙降价"))
        last = dict(content=json.dumps(result),tool_calls=[named_call("dup","search_history",query="价格")])
        original = BranchContext.prepare_context
        def check(context,*args):
            entry = self.board.read()["tasks"][-1]["plan"][-1]
            self.assertIn("核对本期报价", entry["execution"]["steps"])
            self.assertIn("核对甲乙报价", context.objective)
            return original(context,*args)
        with patch.object(BranchContext,"prepare_context",check), patch.object(
                self.agent,"_completion",side_effect=[self.dispatch,{"content":"收到"}]) as main, patch.object(
                ExecutionAgent,"_completion",side_effect=[self.initial,self.read,last]) as worker, patch(
                "chat_agent.evidence.search", side_effect=AssertionError("验收后不应检索")):
            self.agent.reply("只读检查报价")
        self.assertEqual(worker.call_args_list[0].args[2], [])
        self.assertNotIn("核对本期报价", str(main.call_args_list))
        entry = self.board.read()["tasks"][-1]["plan"][-1]
        self.assertEqual(entry["status"], "completed")
        self.assertEqual(entry["execution"]["local"], "核对乙方案")
        self.assertEqual(entry["execution"]["checks"][0]["condition"], "核实价格")
        self.assertEqual(entry["execution"]["checks"][0]["evidence"], entry["evidence_ids"])
        self.assertEqual(entry["execution"]["revisions"][0]["source"], entry["evidence_ids"][0])

    def test_invalid_proof_cannot_mark_task_completed(self):
        bad = dict(content='{"summary":"完成","proof":{"C1":["E9"]}}')
        with patch.object(self.agent,"_completion",side_effect=[self.dispatch,{"content":"需核查"}]), patch.object(
                ExecutionAgent,"_completion",side_effect=[self.initial,self.read,bad]):
            self.agent.reply("检查报价")
        entry = self.board.read()["tasks"][-1]["plan"][-1]
        self.assertEqual(entry["status"], "partial")
        self.assertFalse(entry["execution"]["checks"][0]["evidence"])

    def test_local_html_extraction_exposes_table_tool_to_worker_only(self):
        query = '"赛事.html"提取表格'
        dispatch = dict(tool_calls=[named_call("d","dispatch_task",objective="提取数据")])
        with patch.object(self.agent,"_completion",side_effect=[dispatch,dict(content="未提取")]) as main, patch.object(
                ExecutionAgent,"_completion",side_effect=[dict(content="{}"),dict(content="未提取")]) as worker:
            self.agent.reply(query)
        self.assertIn("extract_web_table", [t["function"]["name"] for t in worker.call_args.args[2]])
        self.assertNotIn("extract_web_table",str(main.call_args_list))

    def test_repeat_warning_allows_change_of_strategy(self):
        loads = [dict(tool_calls=[named_call(str(i),"load_tool_group",groups=["files"])]) for i in range(2)]
        with patch.object(self.agent,"_completion",side_effect=[self.dispatch,dict(content="已核查")]), patch.object(
                ExecutionAgent,"_completion",side_effect=[self.initial,*loads,self.read,
                    dict(content='{"summary":"乙降价","proof":{"C1":["E1"]}}')]) as worker:
            self.agent.reply("检查报价")
        self.assertIn("重复操作未获得新信息",str(worker.call_args_list[3].args[0]))
        self.assertTrue(worker.call_args_list[3].args[2])
        self.assertEqual(self.board.read()["tasks"][-1]["status"],"completed")

    def test_stopped_worker_returns_verified_file_to_main(self):
        from test_table_tools import VLR_HTML
        url = "https://www.vlr.gg/event/stats/9000"
        export = dict(tool_calls=[named_call("t","extract_web_table",url=url)])
        loads = [dict(tool_calls=[named_call(str(i),"load_tool_group",groups=["files"])]) for i in range(3)]
        main_calls = [dict(tool_calls=[named_call("d","dispatch_task",objective="提取赛事数据")]),
                      self.dispatch,dict(content="[[complete]]已核对 CSV")]
        chunks = []
        with patch("chat_agent.table_tools._read_html",return_value=VLR_HTML), patch.object(
                self.agent,"_completion",side_effect=main_calls) as main, patch.object(
                ExecutionAgent,"_completion",side_effect=[export,*loads,dict(content="导出成功，后续探查停止。")]):
            answer = self.agent.reply("提取赛事数据 "+url,on_chunk=chunks.append)
        self.assertEqual(answer,"已核对 CSV")
        self.assertEqual("".join(chunks),answer)
        self.assertEqual(main.call_args.args[2],[])
        report = json.loads(main.call_args.args[0][-1]["content"])
        self.assertIn("重复",report["stop_reason"])
        self.assertNotIn("Scout",str(report))
        file, = report["artifacts"]
        self.assertTrue(file["verified"])
        self.assertEqual((file["root"],file["rows"]),("workspace",2))
        self.assertTrue((self.agent.workspace/file["path"]).is_file())
        task = self.board.read()["tasks"][-1]
        self.assertEqual((task["status"],task["plan"][-1]["status"]),("completed","partial"))

    def test_repeated_search_does_not_reach_backend_twice(self):
        searches = [dict(tool_calls=[named_call(str(i),"search_history",query="甲")]) for i in range(4)]
        with patch.object(self.agent,"_completion",side_effect=[self.dispatch,{"content":"缺证据"}]), patch.object(
                ExecutionAgent,"_completion",side_effect=[self.initial,*searches]) as worker, patch(
                "chat_agent.evidence.search",return_value={"hits":[]}) as search:
            self.agent.reply("检查报价")
        self.assertEqual(search.call_count, 1)
        self.assertEqual(worker.call_args.args[2], [])
        entry = self.board.read()["tasks"][-1]["plan"][-1]
        self.assertEqual(entry["execution"]["duplicates"], 2)
        self.assertEqual(entry["status"], "partial")

    def test_forced_compression_keeps_plan_outside_summary(self):
        for i in range(4):
            self.session.save_turn(i, [dict(role="user",content="之前的报价"*450),
                                       dict(role="assistant",content="收到")], None)
        phases = []
        def complete(bot, messages, emit, tools, max_tokens=None):
            if max_tokens:
                phases.append("压缩")
                self.assertIn("核对甲乙报价",str(messages))
                return dict(content="摘要没有保留任何计划")
            if not phases:
                phases.append("规划")
                return self.initial
            phases.append("执行")
            self.assertIn("核对本期报价",str(messages))
            if messages[-1]["role"] == "user":
                return self.read
            return dict(content='{"summary":"价格下降","proof":{"C1":["E1"]}}')
        with patch.object(self.agent,"_completion",side_effect=[self.dispatch,{"content":"收到"}]), patch.object(
                ExecutionAgent,"_completion",complete), patch("chat_agent.agent._input_budget", side_effect=[1000000,12000]):
            self.agent.reply("检查价格")
        self.assertEqual(phases[:2], ["规划","压缩"])
        self.assertEqual(phases[-1], "执行")
        self.assertEqual(self.session.snapshot().compacted_through, 0)
