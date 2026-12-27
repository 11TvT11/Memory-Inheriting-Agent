"""工具隔离、原文定位和只读子任务的端到端回归测试。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_agent.agent import ExecutionAgent, ChatError, context_usage
from chat_agent.memory import MemoryStore
from chat_agent.result_router import route, _parse
from chat_agent.session_stats import SessionStats
from chat_agent.run_stats import RunStats
from chat_agent.web import read_transcript
from test_agent import named_call


def assistant(call):
    return {"tool_calls": [call]}


def summary():
    return {"content": json.dumps({"summary": "核对完成", "facts": ["有两组数据"],
                                   "gaps": [], "status": "伪造", "job_id": "伪造"})}


class ToolResultTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = MemoryStore(self.root / "memory")
        self.session = self.store.create_session(workspace=str(self.root))
        self.agent = ExecutionAgent("test-key", session=self.session)
        self.call = named_call("first", "read_web_page", url="https://example.com")
        self.data = {"status": "read", "requested_url": "https://example.com",
                     "excerpt": "首段" + "资料" * 2600 + "独有证据" + "内容" * 200}
        self.events = []

    def read(self, agent, ref, **kwargs):
        call = named_call("lookup", "read_tool_result", result_id=ref, **kwargs)
        return agent._run_tool(call, {}, "回查")

    def test_routing_uses_complexity_and_preserves_exact_operations(self):
        self.assertEqual(route("read_web_page", {}, 500), "direct")
        self.assertEqual(route("read_web_page", {}, 5000), "direct")
        self.assertEqual(route("read_web_page", {}, 5001), "delegate")
        self.assertEqual(route("read_web_page", {}, 1900, 3000), "delegate")
        self.assertEqual(route("extract_web_table", {"rows": [[1]] * 12}, 1900), "direct")
        self.assertEqual(route("run_project_tests", {"status": "failed"}, 1200), "direct")
        self.assertEqual(route("run_paper_cut", {"status": "built"}, 16000), "extract")
        self.assertEqual(route("read_web_page", {}, 16000), "split")
        self.assertEqual(route("read_tool_result", {}, 16000), "direct")

    def test_child_isolated_from_history_and_recall_in_same_turn(self):
        self.session.save_turn(0, [{"role": "user", "content": "上轮私有材料"},
                                   {"role": "assistant", "content": "已知"}])
        seen = []

        def respond(messages, emit, tools, max_tokens=None):
            if max_tokens:
                self.assertFalse(tools)
                self.assertEqual(len(messages), 2)
                data = json.loads(messages[1]["content"])
                self.assertNotIn("上轮私有材料", str(messages))
                self.assertIn("独有证据", data["fragment"])
                self.assertTrue(data["description"])
                return summary()
            seen.append(messages)
            if len(seen) == 1:
                return assistant(self.call)
            view = json.loads(messages[-1]["content"])
            if len(seen) == 2:
                self.assertNotIn("独有证据", str(messages))
                self.assertNotIn("伪造", str(messages))
                self.assertEqual(view["metadata"]["status"], "read")
                self.assertEqual(view["analysis"]["summary"], "核对完成")
                return assistant(named_call("again", "read_tool_result",
                                             result_id=view["result_id"], query="独有证据", limit=80))
            self.assertIn("独有证据", view["excerpt"])
            self.assertLessEqual(len(view["excerpt"]), 80)
            return {"content": "完成"}

        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data) as tool, \
                patch.object(self.agent, "_completion", side_effect=respond):
            self.agent.reply("查证", on_tool=self.events.append)
        tool.assert_called_once()
        history = read_transcript(self.session)[0][-1]["tools"]
        self.assertIn("子 Agent 摘要", history[0]["detail"])
        self.assertEqual(history[0]["detail"], self.events[1]["detail"])
        self.assertNotIn("独有证据", str(history))
        self.assertNotIn("独有证据", str(self.session.snapshot().turns))

    def test_adaptive_route_and_model_isolation(self):
        for i in range(4):
            bot = ExecutionAgent("test-key", session=self.session, model="first")
            def respond(messages, emit, tools, max_tokens=None):
                if max_tokens:
                    return summary()
                if messages[-1]["role"] == "user":
                    return assistant(named_call("call"+str(i),"read_web_page",url="https://example.org"))
                view = json.loads(messages[-1]["content"])
                if "analysis" in view:
                    return assistant(named_call("read"+str(i), "read_tool_result", result_id=view["result_id"],
                                                query="独有证据"))
                return {"content":"完成"}
            with patch("chat_agent.tool_registry.read_web_page",return_value=self.data), \
                    patch.object(bot,"_completion",side_effect=respond) as model:
                bot.reply("复核")
                self.assertEqual(model.call_count,4)
        stats = SessionStats(self.session,"first")
        self.assertEqual(stats.direct_limit("read_web_page",5000),8000)
        self.assertEqual(stats.direct_limit("read_local_file",5000),5000)
        self.assertEqual(SessionStats(self.session,"second").direct_limit("read_web_page",5000),5000)
        self.assertNotIn("独有证据",stats.path.read_text(encoding="utf8"))
        self.assertEqual(route("read_web_page",{},5600,8000,8000),"delegate")
        self.assertEqual(route("edit_code",{},5600,50000,8000),"extract")
        with patch("chat_agent.tool_registry.read_web_page",return_value=self.data), \
                patch.object(bot,"_completion",side_effect=[assistant(self.call),{"content":"好"}]) as model:
            bot.reply("继续")
            self.assertEqual(json.loads(model.call_args.args[0][-1]["content"])["mode"],"direct")
        for j in range(12):
            stats.observe("read_web_page",str(j),5600,False,0,1,False)
        stats.save(RunStats(None),True)
        self.assertEqual(stats.direct_limit("read_web_page",5000),5000)

    def test_archived_search_is_bounded_and_workspace_scoped(self):
        data = dict(excerpt="资料"*1200+"旧案HX0123 结果为通过 test-key")
        with patch("chat_agent.tool_registry.read_web_page",return_value=data), \
                patch.object(self.agent,"_completion",side_effect=[assistant(self.call),{"content":"完成"}]):
            self.agent.reply("查验")
        self.session.compact(self.session.snapshot(),1,lambda *_:"以前的摘要")
        reopened = ExecutionAgent("test-key",session=self.store.open_session(self.session.id))
        with patch.object(reopened,"_completion",return_value={"content":"已处理"}) as model:
            reopened.reply("回查历史 HX0123")
            self.assertIn("结果为通过", str(model.call_args.args[0]))
            self.assertNotIn("test-key", str(model.call_args.args[0]))
            reopened.reply("继续工作")
            self.assertNotIn("结果为通过", str(model.call_args.args[0]))
        self.assertFalse(reopened._result_store.archived_evidence(1,"HX0123"))
        self.assertIn("结果为通过",reopened._result_store.archived_evidence(1,"追溯“旧案”"))
        other = ExecutionAgent("test-key",session=self.session,workspace=str(self.root.parent))
        self.assertFalse(other._result_store.archived_evidence(1,"回查 HX0123"))

    def test_corrupt_metrics_do_not_break_chat_or_overwrite_file(self):
        path = self.session.path/"usage.json"
        path.write_text("{invalid",encoding="utf8")
        with self.assertLogs("chat_agent", level="WARNING"), \
                patch.object(self.agent,"_completion",return_value={"content":"好"}):
            self.assertEqual(self.agent.reply("继续"),"好")
        self.assertEqual(path.read_text(encoding="utf8"),"{invalid")
        self.assertEqual(self.session.snapshot().last_turn,1)

    def test_verified_quotes_and_batch_lookup(self):
        def digest(quotes):
            return _parse({"content": json.dumps(dict(summary="结论", evidence=quotes, gaps=[]))}, "", "原文甲乙")
        self.assertEqual(digest(["甲乙"])["evidence"], [{"offset": 2, "quote": "甲乙"}])
        self.assertTrue(digest(["甲乙"])["complete"])
        self.assertFalse(digest(["甲乙","伪造"])["complete"])
        self.assertFalse(digest([])["complete"])
        self.data["excerpt"] += " test-key"
        self.data["next_offset"] = 100
        reply = {"content": json.dumps(dict(summary="核对", evidence=["首段"], gaps=[]))}
        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data), \
                patch.object(self.agent, "_completion", side_effect=[assistant(self.call), reply, {"content":"好"}]) as model:
            self.agent.reply("查证")
        view = json.loads(model.call_args.args[0][-1]["content"])
        self.assertFalse(view["analysis"]["complete"])
        ref = view["result_id"]
        batch = self.read(self.agent, ref, queries=["首段","独有证据","test-key"], limit=120)
        a,b,c = batch["matches"]
        self.assertIn("首段", a["excerpt"])
        self.assertIn("独有证据", b["excerpt"])
        self.assertFalse(c["found"])
        self.assertLessEqual(len(a["excerpt"])+len(b["excerpt"]),120)
        store = self.agent._result_store
        store.record_lookup("read", batch)
        self.assertNotIn("独有证据", str(store.history([dict(tool_call_id="read",content=str(batch))])))
        for invalid in ([],[""],[2],["x"]*7,"word"):
            self.assertIn("error", self.read(self.agent, ref, queries=invalid))

    def test_large_table_local_ranking_recall_and_incomplete_preview(self):
        rows = [["甲","取消",999,"注"*6000], ["乙","有效",800,"注"*6000], ["丙","有效",777,"注"*6000]]
        data = dict(columns=["编号","状态","积分","说明"],rows=rows,row_count=3,preview_truncated=False)
        call = named_call("table", "extract_web_table", url="https://example.com")
        with patch("chat_agent.tool_registry.extract_web_table", return_value=data), \
                patch.object(self.agent, "_completion", side_effect=[assistant(call), {"content":"好"}]) as model:
            self.agent.reply("状态有效的最高积分和分差")
        view = json.loads(model.call_args.args[0][-1]["content"])
        self.assertEqual(view["mode"], "extract")
        self.assertEqual(view["full_table_stats"][1]["top_gap"], "23")
        self.assertIn("777", self.read(self.agent, view["result_id"], query="丙")["excerpt"])
        data.update(rows=[["乙","有效",800,"注"]],preview_truncated=True)
        with patch("chat_agent.tool_registry.extract_web_table", return_value=data), \
                patch.object(self.agent, "_completion", side_effect=[assistant(dict(call,id="other")), {"content":"好"}]) as model:
            self.agent.reply("最高积分")
        self.assertNotIn("full_table_stats", json.loads(model.call_args.args[0][-1]["content"]))

    def test_restart_pagination_branch_and_cross_session_rejection(self):
        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data), \
                patch.object(self.agent, "_completion", side_effect=[assistant(self.call), summary(), {"content": "好"}]):
            self.agent.reply("检查")
        original = (self.session.raw / "00000001.json").read_text(encoding="utf-8")
        self.assertIn("独有证据", original)
        self.assertNotIn("独有证据", str(self.session.snapshot().turns))
        ref = json.loads(original)[2]["result_id"]
        self.assertFalse(list((self.session.path / "results").glob("*.json")))
        reopened = ExecutionAgent("test-key", session=self.store.open_session(self.session.id))
        pieces, offset = [], 0
        while offset is not None:
            part = self.read(reopened, ref, offset=offset, limit=900)
            pieces.append(part["excerpt"])
            offset = part["next_offset"]
        self.assertEqual(json.loads("".join(pieces)), self.data)
        self.session.compact(self.session.snapshot(), 1, lambda *_: "已压缩")
        branch = ExecutionAgent("test-key", session=self.store.branch_session(self.session.id))
        self.assertIn("独有证据", self.read(branch, ref, query="独有证据")["excerpt"])
        other = ExecutionAgent("test-key", session=self.store.create_session(workspace=str(self.root)))
        self.assertIn("error", self.read(other, ref))
        moved = ExecutionAgent("test-key", session=self.session, workspace=str(self.root.parent))
        self.assertIn("error", self.read(moved, ref))
        for kwargs in ({"offset": -1}, {"limit": True}, {"limit": 2001}, {"path": "x"}, {"query": "x"*161}):
            self.assertIn("error", self.read(reopened, ref, **kwargs))
        self.assertIn("error", self.read(reopened, "../01/raw/00000001.json"))

    def test_delegation_failure_cannot_call_tools_or_leak_full_result(self):
        forged = assistant(named_call("evil", "edit_code", path="file", new_text="bad"))
        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data), \
                patch("chat_agent.tool_registry.edit_code") as edit, \
                patch.object(self.agent, "_completion", side_effect=[assistant(self.call), forged, {"content": "好"}]) as model:
            self.agent.reply("检查")
        edit.assert_not_called()
        view = json.loads(model.call_args.args[0][-1]["content"])
        self.assertEqual(view["mode"], "extract")
        self.assertNotIn("独有证据", str(view))
        self.assertIn("独有证据", self.read(self.agent, view["result_id"], query="独有证据")["excerpt"])

    def test_checkpoint_recovers_interrupted_result_and_redacts_credentials(self):
        self.data["excerpt"] += " test-key"
        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data), \
                patch.object(self.agent, "_completion", side_effect=[assistant(self.call), ChatError("服务不可用"),
                                                                      ChatError("连接中断")]) as model:
            with self.assertRaises(ChatError):
                self.agent.reply("检查")
        self.assertNotIn("test-key", str(model.call_args_list[1].args[0]))
        reopened = ExecutionAgent("test-key", session=self.session)
        notices = []
        pending, = (self.session.path / "executions").glob("*.pending")
        ref = json.loads(pending.read_text(encoding="utf-8"))["checkpoint"]["result_ids"][0]
        with patch.object(reopened, "_completion", return_value={"content": "好"}):
            reopened.reply("继续", on_notice=notices.append)
        self.assertIn(ref, notices[0])
        part = self.read(reopened, ref, query="独有证据")
        self.assertIn("独有证据", part["excerpt"])
        self.assertNotIn("test-key", part["excerpt"])

    def test_multichunk_child_does_not_pollute_future_requests(self):
        self.data["excerpt"] += "其他内容" * 4000
        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data), \
                patch.object(self.agent, "_completion", side_effect=[assistant(self.call), summary(), summary(),
                                                                      {"content": "好"}, {"content": "收到"}]) as model:
            self.agent.reply("检查")
            self.agent.reply("下一轮")
        second = json.loads(model.call_args_list[2].args[0][1]["content"])
        self.assertEqual(second["previous"]["summary"], "核对完成")
        self.assertNotIn("独有证据", str(model.call_args.args[0]))
        self.assertLess(context_usage(self.session)["used"], 10000)
        for item in model.call_args.args[0]:
            if item["role"] == "tool":
                self.assertEqual(set(item), {"role", "content", "tool_call_id"})

    def test_new_sessionless_chat_drops_in_memory_references_on_reset(self):
        agent = ExecutionAgent("test-key")
        data = {"text": "字"*900}
        with patch("chat_agent.tool_registry.read_web_page", return_value=data), \
                patch.object(agent, "_completion", side_effect=[assistant(self.call), {"content": "ok"}]) as model:
            agent.reply("检查")
        ref = json.loads(model.call_args.args[0][-1]["content"])["result_id"]
        self.assertEqual(json.loads(self.read(agent, ref)["excerpt"]), data)
        agent.reset()
        self.assertIn("error", self.read(agent, ref))

    def test_direct_result_only_kept_in_working_context_and_raw_archive(self):
        data = {"title":"纪要","excerpt":"中间证据" + "材料"*1200}
        for session in (self.session, None):
            bot = ExecutionAgent("test-key", session=session)
            with patch("chat_agent.tool_registry.read_web_page", return_value=data), \
                    patch.object(bot, "_completion", side_effect=[
                        assistant(self.call), {"content":"完成"}, {"content":"继续"}]) as model:
                bot.reply("查询")
                direct = json.loads(model.call_args_list[1].args[0][-1]["content"])
                self.assertEqual(direct["excerpt"], data["excerpt"])
                bot.reply("下一步")
                history = model.call_args.args[0]
                self.assertNotIn("中间证据", str(history))
                view = json.loads(next(m["content"] for m in history if m["role"]=="tool"))
                self.assertTrue(view["history_only"])
                self.assertEqual(view["title"], "纪要")
                self.assertEqual(view["result_id"], direct["result_id"])
                if session:
                    bot = ExecutionAgent("test-key", session=self.store.open_session(session.id))
                    self.assertNotIn("中间证据", str(session.snapshot().turns))
                self.assertIn("中间证据", self.read(bot, view["result_id"], query="中间证据")["excerpt"])

    def test_metrics_track_child_and_main_separately(self):
        events = []
        usage = {"prompt_tokens":100, "completion_tokens":9, "prompt_cache_hit_tokens":40}
        replies = [dict(message, usage=usage) for message in [assistant(self.call), summary(), {"content":"完成"}]]
        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data), \
                patch.object(self.agent,"_completion",side_effect=replies):
            self.agent.reply("查询", on_stats=events.append)
        end = events[-1]
        self.assertEqual((end["child_calls"], end["requests"], end["measured"]), (1,3,3))
        self.assertEqual((end["input_tokens"],end["output_tokens"],end["cached_tokens"]),(300,27,120))
        self.assertNotIn("usage", str(self.session.snapshot().turns))

    def test_table_followup_only_loads_requested_rows_in_workspace(self):
        rows = [[f"X{i:03}", i, "资料"*15] for i in range(40)]
        data = dict(columns=["编号","分数","备注"], rows=rows, row_count=40, preview_truncated=False)
        call = named_call("table", "extract_web_table", url="https://example.com")
        with patch("chat_agent.tool_registry.extract_web_table", return_value=data), \
                patch.object(self.agent, "_completion", side_effect=[assistant(call), {"content":"完成"},
                             {"content":"已核对"}, {"content":"好"}]) as model:
            self.agent.reply("最高分数")
            self.agent.reply("核对 X012 和 X017")
            evidence = str(model.call_args.args[0])
            self.assertIn("matched_rows", evidence)
            self.assertIn("X039", evidence)
            self.assertNotIn("X013", evidence)
            self.agent.reply("继续")
            self.assertNotIn("matched_rows", str(model.call_args.args[0]))
        other = ExecutionAgent("test-key", session=self.session, workspace=str(self.root.parent))
        self.assertFalse(other._result_store.table_evidence(self.session.snapshot().turns[0][1],"X012"))

    def test_compaction_keeps_reference_even_when_model_omits_it(self):
        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data), \
                patch.object(self.agent, "_completion", side_effect=[assistant(self.call), summary(), {"content": "完成"}]):
            self.agent.reply("查询")
        ref = json.loads(self.session.snapshot().turns[0][1][2]["content"])["result_id"]
        with patch("chat_agent.agent.RECENT_TURNS", 1), \
                patch.object(self.agent, "_completion", side_effect=[{"content": "第二轮"}, {"content": "省略编号"}]) as model:
            self.agent.reply("整理")
        self.assertIn(ref, self.session.snapshot().summary)
        self.assertNotIn("独有证据", str(model.call_args.args[0]))
        self.assertIn("独有证据", self.read(self.agent, ref, query="独有证据")["excerpt"])

    def test_delegate_budget_bounds_requests(self):
        self.data["excerpt"] = "资料" * 42000
        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data), \
                patch("chat_agent.result_router.MAX_CHILD_CALLS", 2), \
                patch.object(self.agent, "_completion", side_effect=[
                    assistant(self.call), summary(), summary(), {"content": "完成"}]) as model:
            self.agent.reply("分析")
        view = json.loads(model.call_args.args[0][-1]["content"])
        self.assertTrue(view["analysis"]["partial"])
        self.assertLess(view["analysis"]["processed_chars"], view["analysis"]["total_chars"])
        self.assertEqual(model.call_count, 4)

    def test_cancelled_child_does_not_restart_model(self):
        def send(messages, emit, tools, max_tokens=None):
            if max_tokens:
                self.agent.cancelled = lambda: True
                return summary()
            return assistant(self.call)

        with patch("chat_agent.tool_registry.read_web_page", return_value=self.data) as read, \
                patch.object(self.agent, "_completion", side_effect=send) as model:
            with self.assertRaisesRegex(ChatError, "停止"):
                self.agent.reply("检查")
        self.assertEqual(model.call_count, 2)
        read.assert_called_once()
        self.assertEqual(len(list((self.session.path / "results").glob("*.json"))), 1)

    def test_medium_failed_test_keeps_returncode_and_does_not_grant_approval(self):
        result = {"status": "failed", "returncode": 1, "output": "测试失败" * 400}
        with patch("chat_agent.tool_registry.run_project_tests", return_value=result) as runner, \
                patch.object(self.agent, "_completion", side_effect=[
                    assistant(named_call("tests", "run_project_tests")), {"content": "报告"}]) as model:
            self.agent.reply("分析失败原因")
        self.assertIsNone(runner.call_args.kwargs["approve"])
        view = json.loads(model.call_args.args[0][-1]["content"])
        self.assertEqual(view["mode"], "direct")
        self.assertEqual(view["returncode"], 1)
        self.assertEqual(view["output"], result["output"])
        self.assertEqual(model.call_count, 2)
