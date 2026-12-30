"""任务图、版本校验及执行分支的集成测试。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from chat_agent.agent import ChatAgent, ExecutionAgent
from chat_agent.memory import MemoryStore
from chat_agent.safe_tools import read_local_file
from chat_agent.task_board import TaskBoard
from chat_agent.tool_results import ResultStore
from chat_agent.parallel import investigate
from types import SimpleNamespace
from chat_agent.task_graph import KnowledgeGraph, TaskGraph
from chat_agent.selection import Selection, PageSelection
from test_agent import named_call


class GraphTests(unittest.TestCase):
    def test_transitive_invalidation_and_rewire(self):
        g = KnowledgeGraph()
        g.put("a", "fact", 3)
        g.put("b", "fact", 2)
        g.put("c", "rule", 5, ["a"])
        g.put("d", "conclusion", True, ["b", "c"])
        with self.assertRaises(ValueError):
            g.put("a", "fact", 4, ["d"])
        self.assertTrue(g.get("d"))
        g.put("a", "fact", 7)
        self.assertIsNone(g.get("c"))
        self.assertIsNone(g.get("d"))
        self.assertEqual(g.get("b"), 2)
        with self.assertRaises(ValueError):
            g.put("bad", "conclusion", 0, ["c"])
        g.put("c", "rule", 0, ["b"])
        g.invalidate("a")
        self.assertEqual(g.get("c"), 0)

    def test_rule_change_recomputes_prior_decisions(self):
        g = KnowledgeGraph()
        for k in ("goal","one","two","three"):
            g.put(k, "fact", k)
        view = Selection(g, "orders")
        view.append("one", ("A","x",40), "e1")
        view.append("two", ("B","x",24), "e2")
        view.limit("one", "x", 40)
        view.exclude("one", [])
        self.assertEqual(view.evaluate()["ids"], ["A","B"])
        view.limit("three", "x", 30)
        self.assertIsNone(g.get("orders:selection"))
        self.assertEqual(view.evaluate()["ids"], ["B"])
        view.exclude("three", ["B"])
        self.assertEqual(view.evaluate()["count"], 0)
        g.invalidate("one")
        self.assertIsNone(view.evaluate())

    def test_unknown_change_cannot_be_certified(self):
        task = TaskGraph(None, Path.cwd(), "筛选")
        pages = PageSelection(task, "a.txt")
        task.graph.put("file", "fact", "x")
        pages.observe(dict(path="a.txt",start_line=1, content=(
            "规则：仅类别设备且价格不超过32元。批次编号为甲。另加特殊例外。"
            "记录 P2，类别设备，价格31元。下一页：结束。")), "file", "ref")
        self.assertFalse(pages.enabled)
        self.assertIsNone(pages.result)


class FileGraphTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root/"a.txt"
        self.file.write_text("报价为12元\n供货方乙", encoding="utf8")
        self.session = MemoryStore(self.root/"memory").create_session(workspace=temp.name)
        self.board = TaskBoard(self.session, self.root)
        self.board.start("a"*32,"查报价",None)
        self.task = TaskGraph(self.board, self.root, "查报价")
        self.call = named_call("a","read_local_file",path="a.txt")
        self.plan = dict(objective="读取 a.txt", rationale="查价格")
        self.scope = dict(contract=self.plan)

    def load(self):
        return read_local_file("a.txt",root=self.root)

    def register(self):
        self.task.read(self.call, self.load, self.scope)
        self.task.conclude(self.scope, dict(task_id="x",summary="报价12",status="completed",
                                           evidence_ids=["ref"]), [dict(name="read_local_file",status="ok")])

    def test_reload_and_invalidate_after_edit(self):
        self.register()
        again = TaskGraph(self.board, self.root,"查报价")
        self.assertTrue(again.graph.get("result:x"))
        self.file.write_text("报价已调整为300元",encoding="utf8")
        again.refresh()
        self.assertIsNone(again.graph.get("result:x"))
        self.assertIsNone(TaskGraph(self.board,self.root,"查报价").graph.get("result:x"))

    def test_constraints_goal_and_version(self):
        self.register()
        self.assertEqual(self.task.duplicate(dict(self.plan,rationale="换个原因")), "x")
        self.assertFalse(self.task.duplicate(dict(self.plan,constraints="核对税费")))
        self.task.rule("更正：改为查库存")
        self.assertFalse(self.task.duplicate(self.plan))
        self.assertTrue(self.task.graph.get("file:a.txt"))

    def test_read_cache_parallel_and_fresh(self):
        def get(i):
            return self.task.read(self.call, self.load, {})[1]
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(get, range(10))), 9)
        self.assertFalse(self.task.read(self.call,self.load,dict(fresh=True))[1])
        page = named_call("b","read_local_file",path="a.txt",start_line=2)
        self.assertFalse(self.task.read(page, lambda:read_local_file("a.txt",2,root=self.root),{})[1])
        self.file.write_text("新价格1",encoding="utf8")
        result, hit = self.task.read(self.call,self.load,{})
        self.assertFalse(hit)
        self.assertEqual(result["content"],"新价格1")

    def test_failed_call_never_cached(self):
        for _ in range(2):
            self.assertFalse(self.task.read(self.call,lambda:dict(error="失败"),{})[1])
        self.assertFalse(self.task.read(self.call,self.load,{})[1])

    def test_same_goal_different_reason_reuses_report(self):
        bot = ChatAgent("test-key",session=self.session)
        def dispatch(i):
            return dict(tool_calls=[named_call(i,"dispatch_task",objective="读取 a.txt",rationale=i)])
        worker = [dict(tool_calls=[self.call]),dict(content="报价12元")]
        with patch.object(bot,"_completion",side_effect=[dispatch("d1"),dispatch("d2"),dict(content="12元")]), \
                patch.object(ExecutionAgent,"_completion",side_effect=worker) as invoke:
            self.assertEqual(bot.reply("读取 a.txt 的报价"), "12元")
            self.assertEqual(invoke.call_count, 2)

    def test_internal_proof_never_changes_product(self):
        (self.root/"b.txt").write_text("库存8",encoding="utf8")
        bot = ChatAgent("test-key",session=self.session)
        dispatch = dict(tool_calls=[named_call("d","dispatch_task",objective="读取 a.txt 和 b.txt",
                                              acceptance="核对两份凭据")])
        worker = [dict(content="{}"),dict(tool_calls=[self.call,named_call("b","read_local_file",path="b.txt")]),
                  dict(content="12,8"),dict(content=json.dumps({"C1":["E1","E2"]}))]
        with patch.object(bot,"_completion",side_effect=[dispatch,dict(content="12,8")]) as main, \
                patch.object(ExecutionAgent,"_completion",side_effect=worker) as invoke:
            self.assertEqual(bot.reply("核对两个文件"), "12,8")
            self.assertEqual(invoke.call_args.args[2], [])
            report = json.loads(main.call_args.args[0][-1]["content"])
            self.assertEqual(report["status"],"completed")
            self.assertEqual(report["summary"],"12,8")
            self.assertEqual(len(report["evidence_ids"]),2)

    def test_recovery_checks_snapshot_and_version(self):
        store = ResultStore(self.session,self.root,"test-key",{})
        store.begin(1)
        value, _ = self.task.read(self.call,self.load,self.scope)
        ref = store.stage(json.dumps(value,ensure_ascii=False))
        self.task.attach(self.call,ref,self.scope)
        restored = TaskGraph(self.board,self.root,"查报价")
        saved, hit = restored.read(self.call,lambda:self.fail("不应重读文件"),{},store)
        self.assertTrue(hit)
        self.assertEqual(saved, value)
        store.commit([])
        missing = TaskGraph(self.board,self.root,"查报价")
        self.assertFalse(missing.read(self.call,self.load,{},store)[1])
        self.file.write_text("已更正",encoding="utf8")
        self.assertFalse(restored.read(self.call,self.load,{},store)[1])

    def test_parallel_boundaries(self):
        scope = dict(node=dict(depth=2),runtime=None,stats=SimpleNamespace(limits={}),
                     run=SimpleNamespace(remaining=10))
        parent = SimpleNamespace(scope=scope)
        def check(tasks):
            call = named_call("x","parallel_read_tasks",objectives=tasks)
            self.assertIn("error",investigate(parent,call,"检查"))
        for tasks in ([],["甲"],["甲","甲 "],["甲","乙","丙","丁"]):
            check(tasks)
        scope["node"]["depth"]=3
        check(["甲","乙"])
        scope["node"]["depth"]=2
        scope["forked"]=True
        check(["甲","乙"])

    def test_three_grandchildren_and_no_recursive_delegation(self):
        bot = ChatAgent("test-key",session=self.session)
        dispatch = dict(tool_calls=[named_call("d","dispatch_task",objective="并行核对三个文件")])
        def worker(branch,messages,emit,tools,max_tokens=None):
            names = [t["function"]["name"] for t in tools]
            if branch.scope["node"]["depth"] == 2:
                if messages[-1]["role"]=="user":
                    self.assertIn("parallel_read_tasks",names)
                    return dict(tool_calls=[named_call("p","parallel_read_tasks", objectives=["甲","乙","丙"])])
                self.assertNotIn("parallel_read_tasks", names)
                return dict(content="核对完成")
            self.assertNotIn("parallel_read_tasks", names)
            if messages[-1]["role"]=="user":
                return dict(tool_calls=[self.call])
            return dict(content="报价12元")
        with patch.object(bot,"_completion",side_effect=[dispatch,dict(content="完成")]) as main, \
                patch.object(ExecutionAgent,"_completion",worker):
            self.assertEqual(bot.reply("并行核对资料"),"完成")
            self.assertEqual(main.call_args.args[2],[])
        data = json.loads((self.session.raw/"00000001.json").read_text(encoding="utf8"))[-1]["task"]
        branches = [n for n in data["tree"] if n["kind"]=="worker"]
        self.assertEqual([n["depth"] for n in branches],[2,3,3,3])
        self.assertEqual({n["parent"] for n in branches[1:]},{branches[0]["id"]})
        self.assertEqual(data["graph"]["reused"],2)
        self.assertEqual(data["status"],"completed")
