"""执行凭证、名单逐项核对与跨版本分段读取的回归测试。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from chat_agent.agent import ChatAgent, ExecutionAgent
from chat_agent.decision import requires_execution, TaskTree, retained_answer
from chat_agent.memory import MemoryStore
from chat_agent.branch_plan import BranchPlan
from chat_agent.state_store import dependencies
from chat_agent.radar import roster
from chat_agent.safe_tools import ToolError
from chat_agent.task_board import TaskBoard
from chat_agent.cognition import Cognition
from test_agent import named_call


class ExecutionFactsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.session = MemoryStore(self.root/"memory").create_session(workspace=folder.name)
        self.bot = ChatAgent("fake", session=self.session)

    def test_force_one_worker_without_leaking_draft(self):
        (self.root/"a.txt").write_text("已找到", encoding="utf8")
        chunks = []
        def reply(messages, emit, tools, max_tokens=None):
            if tools:
                emit("已重新核对缺四人")
                return dict(content="已重新核对缺四人")
            return dict(content="已找到")
        calls = [dict(tool_calls=[named_call("r","read_local_file",path="a.txt")]),dict(content="已找到")]
        with patch.object(self.bot,"_completion",side_effect=reply),patch.object(ExecutionAgent,"_completion",side_effect=calls):
            self.bot.reply("重新跑一下，看看哪些缺了我去添加",on_chunk=chunks.append)
        self.assertEqual("".join(chunks),"已找到")
        task = json.loads((self.session.raw/"00000001.json").read_text("utf8"))[-1]["task"]
        self.assertEqual(len(task["contracts"]),1)
        self.assertEqual(task["calls"],1)
        self.assertTrue(task["execution_facts"][0]["evidence"])
        self.assertNotIn("缺四人",str(self.session.snapshot()))

    def test_unverified_result_is_not_learned(self):
        with patch.object(self.bot,"_completion",return_value=dict(content="已重新核对缺四人")),patch.object(
                ExecutionAgent,"_completion",return_value=dict(content="已重新核对缺四人")):
            result = self.bot.reply("重新跑一下，看看哪些缺了我去添加")
        self.assertNotIn("缺四人", result)
        board = TaskBoard(self.session,self.root)
        self.assertEqual(board.read()["tasks"][-1]["status"],"partial")
        self.assertFalse(Cognition(board).view()["knowledge"])

    def test_dispatch_respects_negation_scope(self):
        self.assertTrue(requires_execution("重新跑一下，不要覆盖文件"))
        self.assertFalse(requires_execution("不要重新跑一下"))
        self.assertFalse(requires_execution("如何从 a.html 提取表格", True))
        self.assertTrue(requires_execution("从 a.html 提取表格，不要改原文件", True))

    def test_only_current_successful_results_are_facts(self):
        tree = TaskTree("fake",None)
        node = tree.start(tree.root,"执行","worker")
        events = [dict(name=name, status=status, evidence_ref=str(i),fact=dict(index=i))
                  for i,(name,status) in enumerate([("search_history","ok"),("read_local_file","error"),
                    ("read_tool_result","ok"),("read_local_file","ok"),("read_local_file","ok")])]
        events[-1]["reused"] = True
        refs = [str(i) for i in range(len(events))]
        records = [dict(role="tool",result_id=ref,content="{}") for ref in refs]
        report = tree.report(node,"不可信结果",events,refs,records)
        self.assertEqual(report["fresh_evidence"],["3"])
        self.assertEqual(report["facts"],[dict(index=3,evidence_ref="3")])
        self.assertNotIn("不可信结果", retained_answer("未完成",[report],False))

    def test_plan_drops_old_version_and_accepts_overlapping_lines(self):
        plan = BranchPlan(self.session.snapshot(), dict(objective="检查文件"),"fake",lambda _: None)
        for i,(start,version) in enumerate([(1,"a"),(2,"a"),(1,"b")]):
            plan.observe(named_call(str(i),"read_local_file",path="a.txt"),
                         dict(name="read_local_file",target="a.txt",status="ok"),
                         dict(path="a.txt",start_line=start,content="行\n行",file_version=version),str(i),"")
            if i == 1:
                self.assertEqual(plan.resolve("a.txt 第2行：行"),"E2")
        self.assertIsNone(plan.resolve("E1"))
        self.assertIsNone(plan.resolve("E2"))
        self.assertEqual(plan.resolve("E3"),"E3")

    def test_rendered_receipt_required_for_repair(self):
        plan = BranchPlan(self.session.snapshot(), dict(objective="制作视频"),"fake",lambda _: None)
        plan.revise(dict(local="制作视频",steps=["交付"],checks=["完成渲染"]),initial=True)
        call = named_call("x","run_paper_cut")
        item = dict(name="run_paper_cut",target="项目",status="ok")
        plan.observe(call,item,dict(status="built"),"a","")
        self.assertIsNone(plan.repair_request("完成构建"))
        plan.observe(call,dict(item,artifact=dict(path="a.mp4")),dict(status="rendered",delivered="a.mp4"),"b","")
        self.assertTrue(plan.repair_request("已交付"))
        self.assertIsNone(plan.repair_request('{"proof":{"C1":["E9"]}}'))
        self.assertFalse(plan.accept(dict(summary="已交付",proof={"C1":["E1"]})))
        self.assertTrue(plan.accept(dict(summary="已交付",proof={"C1":["E2"]})))

    def test_discussion_does_not_dispatch_on_claim_words(self):
        with patch.object(self.bot, "_completion", return_value=dict(content="已生成指的是已写入文件。")), patch.object(
                ExecutionAgent, "_completion") as worker:
            self.bot.reply("只讨论已生成是什么意思，不要调用工具")
        worker.assert_not_called()

    def test_blocked_video_is_not_a_receipt(self):
        from chat_agent.tool_activity import describe
        blocked = describe(named_call("r","run_paper_cut",action="render"),dict(status="blocked",message="缺少工程"))
        self.assertEqual(blocked["status"], "error")

    def test_receipt_numbers_come_from_archived_calls(self):
        from chat_agent.decision import receipt_lines
        from chat_agent.branch_plan import document
        fence = chr(96)*3
        result = document("结果\n"+fence+'json\n{"summary":"完成","proof":{"C1":["E4"]}}\n'+fence)
        self.assertEqual(result["proof"],{"C1":["E4"]})
        calls = [named_call("x","run_cli",action="file_info",path="a.mp4")]
        records = [dict(tool_calls=calls),dict(role="tool",tool_call_id="x",result_id="ok",
                   content=json.dumps(dict(path="a.mp4",type="file",size_bytes=1234)))]
        execution = dict(sources={"E4":"ok"})
        self.assertEqual(receipt_lines(execution,records,["ok"]),["E4 · a.mp4 · 1,234 字节"])
        self.assertFalse(receipt_lines(execution,records,[]))

    def test_empty_worker_retries_before_any_operation(self):
        (self.root/"a.txt").write_text("已找到", encoding="utf8")
        responses = [dict(content="已核实旧结果"),
                     dict(tool_calls=[named_call("r","read_local_file",path="a.txt")]),dict(content="已找到")]
        with patch.object(self.bot,"_completion",return_value=dict(content="已找到")), patch.object(
                ExecutionAgent,"_completion",side_effect=responses) as worker:
            self.bot.reply("重新核实一下")
        self.assertEqual(worker.call_count,3)
        task = json.loads((self.session.raw/"00000001.json").read_text("utf8"))[-1]["task"]
        self.assertEqual(task["calls"],1)
        self.assertEqual(len(task["execution_facts"]),1)

    def test_ranges_and_revisions(self):
        def read(start,version):
            return dict(source=dict(kind="file",path="a.txt",start=start,count=40),
                        content=json.dumps(dict(file_version=version)),result_id=version+str(start))
        batch=[read(1,"a"),read(41,"a"),read(1,"a")]
        self.assertEqual([r["ref"] for r in dependencies(batch)],["a1","a41"])
        self.assertEqual([r["ref"] for r in dependencies(batch+[read(41,"b")])],["b41"])

    def test_named_missing_photos_and_no_score_team(self):
        for name in ["ABC","XYZ"]:
            (self.root/"photos"/name).mkdir(parents=True)
        (self.root/"photos/ABC/bob.png").write_bytes(b"\x89PNG\r\n\x1a\n"+b"0"*50)
        (self.root/"names.csv").write_text("选手\nBob ABC\nAnn ABC\n",encoding="utf8")
        ctx=SimpleNamespace(root=self.root,secret="fake")
        result=roster(ctx,dict(csv_path="names.csv",portraits="photos"))["audit"]
        self.assertEqual((result["total"],result["matched"],result["missing"]),(2,1,["ABC/Ann"]))
        self.assertEqual(result["without_scores"],["XYZ"])
        with self.assertRaises(ToolError):
            roster(ctx,dict(csv_path="../names.csv",portraits="photos"))
