"""验证上下文保留、超限重试、检查点与任务边界。"""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from chat_agent.agent import ExecutionAgent, ChatError
from chat_agent.memory import MemoryStore
from chat_agent.provider import ContextOverflow
from test_agent import named_call


def batch(*ids):
    return {"tool_calls": [named_call(str(i), "read_local_file", path=f"{i}.txt") for i in ids]}


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        budget = patch.dict(os.environ, AGENT_INPUT_BUDGET="50000")
        budget.start()
        self.addCleanup(budget.stop)
        self.session = MemoryStore(Path(temp.name) / "memory").create_session()
        self.agent = ExecutionAgent("dummy", session=self.session)
        self.events = []

    def chat(self):
        return self.agent.reply("完成任务", on_context=self.events.append)

    def test_early_compaction_keeps_newest_whole_turns(self):
        for i in range(8):
            self.session.save_turn(i, [{"role": "user", "content": str(i)},
                                       {"role": "assistant", "content": "旧" * 4200}])
        with patch.object(self.agent, "_completion", return_value={"content": "摘要"}) as model:
            self.chat()
        request = model.call_args.args[0]
        self.assertEqual([m["content"] for m in request if m["role"] == "user"], ["6", "7", "完成任务"])
        progress = [e for e in self.events if e["phase"] == "history"]
        self.assertTrue(37500 <= progress[0]["used"] < 50000)
        self.assertEqual(progress[0]["done"], 0)
        self.assertEqual(progress[-1]["done"], 6)
        self.assertLess(self.events[-1]["used"], 17500)
        self.assertEqual(len(list(self.session.raw.glob("*.json"))), 9)

    def test_overflow_retries_model_without_replaying_tool(self):
        responses = iter([batch(1), ContextOverflow("超限"), {"content": "完成"}])

        def send(messages, emit, tools, max_tokens=None):
            if max_tokens:
                return {"content": "已读 1.txt"}
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            return response

        with patch.object(self.agent, "_completion", side_effect=send), \
                patch.object(self.agent, "_run_tool", return_value={"text": "文" * 18000}) as tool:
            self.assertEqual(self.chat(), "完成")
        tool.assert_called_once()
        phases = [e["phase"] for e in self.events]
        self.assertIn("overflow", phases)
        self.assertIn("fragment", phases)
        sizes = [e["used"] for e in self.events if e["phase"] == "ready"]
        self.assertLess(sizes[-1], sizes[-2])
        raw = (self.session.raw / "00000001.json").read_text(encoding="utf-8")
        self.assertIn("文" * 18000, raw)

    @patch("chat_agent.agent.MAX_TOOL_CALLS", 2)
    @patch("chat_agent.agent.MAX_TOOL_ROUNDS", 1)
    def test_extend_across_batches_and_within_one_batch(self):
        with patch.object(self.agent, "_completion", side_effect=[
                batch(1, 2, 3), batch(4), {"content": "完成"}]), \
                patch.object(self.agent, "_run_tool", return_value={"ok": True}) as tool:
            self.chat()
        self.assertEqual(tool.call_count, 4)
        self.assertEqual([e["cycle"] for e in self.events if e["phase"] == "continue"], [1, 2, 3])
        turns = self.session.snapshot().turns
        self.assertEqual(len(turns), 1)
        self.assertEqual([m["tool_call_id"] for m in turns[0][1] if m["role"] == "tool"], ["1","2","3","4"])
        receipt, = (self.session.path / "executions").glob("*.completed")
        self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["checkpoint"]["calls"], 4)

    @patch("chat_agent.agent.MAX_TOOL_CALLS", 1)
    @patch("chat_agent.agent.MAX_AUTO_CONTINUATIONS", 1)
    def test_extension_limit_forces_final_answer(self):
        with patch.object(self.agent, "_completion", side_effect=[batch(1), batch(2), {"content": "暂停"}]) as model, \
                patch.object(self.agent, "_run_tool", return_value={"ok": True}) as tool:
            self.assertEqual(self.chat(), "暂停")
        self.assertEqual(tool.call_count, 2)
        self.assertEqual(model.call_args.args[2], [])

    @patch("chat_agent.agent.MAX_TOOL_ROUNDS", 1)
    def test_restart_reports_checkpoint_without_replaying_tools(self):
        with patch.object(self.agent, "_completion", side_effect=[batch(1), ChatError("断线")]), \
                patch.object(self.agent, "_run_tool", return_value={"text": "private body"}):
            with self.assertRaises(ChatError):
                self.chat()
        pending, = (self.session.path / "executions").glob("*.pending")
        self.assertNotIn("private body", pending.read_text(encoding="utf-8"))
        resumed = ExecutionAgent("dummy", session=self.session)
        with patch.object(resumed, "_completion", return_value={"content": "ok"}) as model, \
                patch.object(resumed, "_run_tool") as tool:
            resumed.reply("继续")
        self.assertIn("完成任务", model.call_args.args[0][0]["content"])
        tool.assert_not_called()

    def test_denial_stops_remaining_operations(self):
        with patch.object(self.agent, "_completion", side_effect=[batch(1, 2), {"content": "停止"}]) as model, \
                patch.object(self.agent, "_run_tool", return_value={"status": "denied"}) as tool:
            self.chat()
        tool.assert_called_once()
        self.assertEqual(model.call_args.args[2], [])

    def test_failures_are_bounded(self):
        with patch.object(self.agent, "_completion", side_effect=[batch(1,2,3,4), {"content": "停止"}]), \
                patch.object(self.agent, "_run_tool", return_value={"error": "失败"}) as tool:
            self.chat()
        self.assertEqual(tool.call_count, 3)

    def test_stop_between_operations(self):
        with patch.object(self.agent, "_completion", return_value=batch(1, 2)), \
                patch.object(self.agent, "_run_tool", return_value={"ok": True}) as tool:
            self.agent.cancelled = lambda: tool.called
            with self.assertRaisesRegex(ChatError, "停止"):
                self.chat()
        tool.assert_called_once()

    def test_http_errors_are_classified_without_displaying_service_data(self):
        for detail, expected in [(b"context_length_exceeded", ContextOverflow), (b"wrong field", ChatError)]:
            error = HTTPError("unused", 400, "", {}, io.BytesIO(detail))
            with patch("chat_agent.provider.urlopen", side_effect=error):
                with self.assertRaises(ChatError) as failure:
                    self.agent._completion([], lambda _: None, [])
            self.assertIs(type(failure.exception), expected)
            self.assertNotIn(detail.decode(), str(failure.exception))

    def test_repeated_no_progress_stops(self):
        calls = [named_call(str(i), "read_local_file", path="same.txt") for i in range(5)]
        with patch.object(self.agent, "_completion", side_effect=[{"tool_calls": calls}, {"content": "停止"}]), \
                patch.object(self.agent, "_run_tool", return_value={"text": "same"}) as tool:
            self.chat()
        self.assertEqual(tool.call_count, 3)

    def test_history_summary_overflow_falls_back_to_fragments(self):
        self.session.save_turn(0, [{"role": "user", "content": "原" * 32000},
                                   {"role": "assistant", "content": "旧回答"}])
        responses = [ContextOverflow("超限"), ContextOverflow("缩小片段")]

        def send(messages, emit, tools, max_tokens=None):
            if max_tokens and responses:
                raise responses.pop()
            return {"content": "摘要" if max_tokens else "完成"}

        with patch.object(self.agent, "_completion", side_effect=send):
            self.assertEqual(self.chat(), "完成")
        self.assertEqual([e["phase"] for e in self.events].count("overflow"), 2)
        self.assertEqual(self.session.snapshot().compacted_through, 1)

    def test_unrelated_errors_never_retry(self):
        with patch.object(self.agent, "_completion", side_effect=ChatError("限流")) as model:
            with self.assertRaisesRegex(ChatError, "限流"):
                self.chat()
            model.assert_called_once()
