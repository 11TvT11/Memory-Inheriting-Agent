"""覆盖跨轮次、不同通信方式及工具调用中断场景的回归测试。"""
import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_agent.agent import ExecutionAgent, ChatError, INPUT_BUDGET
from chat_agent.memory import MemoryStore, SessionBusy, MemoryError
from test_agent import DSML_CALL, named_call


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = MemoryStore(self.root / "memory")
        self.session = self.store.create_session(workspace=str(self.root))
        self.agent = ExecutionAgent("test-key", session=self.session)

    def test_budget(self):
        self.assertEqual(INPUT_BUDGET, 1_000_000)

    @patch("chat_agent.tool_registry.run_cli", return_value={"entries": []})
    def test_dsml_ids_are_unique_across_turns(self, run):
        with patch.object(self.agent, "_completion", side_effect=[
                {"content": DSML_CALL}, {"content": "ok"},
                {"content": DSML_CALL}, {"content": "ok"}]):
            self.agent.reply("list")
            self.agent.reply("list again")
        self.assertEqual(run.call_count, 2)

    def test_workspace_refreshed_between_turns(self):
        override = ExecutionAgent("test-key", session=self.session, workspace=str(self.root))
        self.store.update_session(self.session.id, workspace=str(self.root.parent))
        for agent, expected in [(self.agent, self.root.parent), (override, self.root)]:
            with patch.object(agent, "_completion", return_value={"content": "ok"}) as send:
                agent.reply("hello")
                self.assertEqual(agent.workspace, expected)
                self.assertIn(str(expected), send.call_args.args[0][0]["content"])

    @patch("chat_agent.tool_registry.edit_code", return_value={"ok": True})
    def test_disconnect_after_write_keeps_receipt_and_warns_once(self, edit):
        call = named_call("edit", "edit_code", path="demo.py", new_text="PRIVATE_BODY")

        def disconnect(event):
            if event["phase"] == "end":
                raise BrokenPipeError()

        with patch.object(self.agent, "_completion", return_value={"tool_calls": [call]}):
            with self.assertRaises(BrokenPipeError):
                self.agent.reply("write", on_tool=disconnect)
        self.assertFalse(self.session.snapshot().turns)
        journal = self.session.path / "executions"
        receipt, = journal.glob("*.pending")
        content = receipt.read_text(encoding="utf-8")
        self.assertNotIn("PRIVATE_BODY", content)
        self.assertEqual(json.loads(content)["steps"][0]["status"], "ok")
        notices = []
        resumed = ExecutionAgent("test-key", session=self.session)
        with patch.object(resumed, "_completion", return_value={"content": "ok"}) as send:
            resumed.reply("continue", on_notice=notices.append)
            self.assertIn("demo.py", notices[0])
            self.assertIn("demo.py", send.call_args.args[0][0]["content"])
            resumed.reply("hello", on_notice=notices.append)
        self.assertEqual(len(notices), 1)
        edit.assert_called_once()
        self.assertFalse(receipt.exists())

    @patch("chat_agent.tool_registry.edit_code", side_effect=RuntimeError("crash"))
    def test_uncertain_execution_survives_exception(self, edit):
        call = named_call("edit", "edit_code", path="x", new_text="data")
        with patch.object(self.agent, "_completion", return_value={"tool_calls": [call]}):
            with self.assertRaises(RuntimeError):
                self.agent.reply("write")
        path, = (self.session.path / "executions").glob("*.pending")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["steps"][0]["status"], "unknown")

    def test_session_lease_rejects_conflicts_before_any_model_request(self):
        other = self.store.create_session()
        with self.session.turn_lock(), patch.object(self.agent, "_completion") as send:
            with self.assertRaises(SessionBusy):
                self.agent.reply("write")
            with self.assertRaises(SessionBusy):
                self.store.update_session(self.session.id, workspace=str(self.root.parent))
            with self.assertRaises(SessionBusy):
                self.store.delete_session(self.session.id)
            self.store.update_session(other.id, title="independent")
            send.assert_not_called()
        self.store.update_session(self.session.id, title="released")

    def test_ephemeral_budget_and_invalid_override(self):
        agent = ExecutionAgent("test-key")
        with patch.object(agent, "_completion") as send:
            with patch.dict(os.environ, AGENT_INPUT_BUDGET="1000001"), self.assertRaises(ChatError):
                agent.reply("test")
            with patch.dict(os.environ, AGENT_INPUT_BUDGET="10000"), self.assertRaises(MemoryError):
                agent.reply("字" * 11000)
            send.assert_not_called()

    def test_registry_rejects_private_arguments(self):
        for name in ("root", "policy", "secret", "api_key", "approve"):
            with self.subTest(name=name), patch("chat_agent.tool_registry.edit_code") as edit:
                call = named_call("edit", "edit_code", path="x", new_text="y", **{name: "fake"})
                self.assertIn("error", self.agent._run_tool(call, {}, "write"))
                edit.assert_not_called()

    @patch("chat_agent.tool_registry.edit_code", return_value={"ok": True})
    def test_save_failure_preserves_receipt(self, edit):
        call = named_call("edit", "edit_code", path="file.txt", new_text="hello")
        with patch.object(self.agent, "_completion", side_effect=[{"tool_calls": [call]}, {"content": "ok"}]), \
                patch.object(self.session, "save_turn", side_effect=MemoryError("disk full")):
            with self.assertRaises(MemoryError):
                self.agent.reply("write")
        self.assertEqual(len(list((self.session.path / "executions").glob("*.pending"))), 1)
        edit.assert_called_once()

    def test_real_edit_and_model_failure_reopen_without_replaying(self):
        path = self.root / "receipt.txt"
        approvals = []
        call = named_call("edit", "edit_code", path=path.name, new_text="saved")

        def approve(request):
            approvals.append(request)
            return request.action == "edit_code" and Path(request.path) == path

        with patch.object(self.agent, "_completion", side_effect=[
                {"tool_calls": [call]}, ChatError("connection lost")]):
            with self.assertRaisesRegex(ChatError, "connection lost"):
                self.agent.reply("write", on_approve=approve)
        self.assertEqual(path.read_text(encoding="utf-8"), "saved")
        pending, = (self.session.path / "executions").glob("*.pending")
        self.assertIs(json.loads(pending.read_text(encoding="utf-8"))["steps"][0]["approved"], True)
        self.assertFalse(self.session.snapshot().turns)
        resumed = ExecutionAgent("test-key", session=self.store.open_session(self.session.id))
        notices = []
        with patch.object(resumed, "_completion", return_value={"content": "ok"}):
            resumed.reply("check", on_notice=notices.append, on_approve=approve)
        self.assertIn("receipt.txt [ok]", notices[0])
        self.assertEqual(len(approvals), 1)
        self.assertEqual(len(list((self.session.path / "executions").glob("*.recovered"))), 1)

    def test_receipt_write_failure_prevents_execution(self):
        call = named_call("edit", "edit_code", path="x", new_text="data")
        with patch("chat_agent.executions._atomic_write", side_effect=OSError("disk full")), \
                patch("chat_agent.tool_registry.edit_code") as edit, \
                patch.object(self.agent, "_completion", return_value={"tool_calls": [call]}):
            with self.assertRaises(MemoryError):
                self.agent.reply("write")
            edit.assert_not_called()

    def test_denied_edit_is_never_applied(self):
        call = named_call("edit", "edit_code", path="denied.txt", new_text="not saved")
        with patch.object(self.agent, "_completion", side_effect=[
                {"tool_calls": [call]}, ChatError("connection lost")]):
            with self.assertRaises(ChatError):
                self.agent.reply("write", on_approve=lambda _: False)
        pending, = (self.session.path / "executions").glob("*.pending")
        step = json.loads(pending.read_text(encoding="utf-8"))["steps"][0]
        self.assertIs(step["approved"], False)
        self.assertEqual(step["status"], "skipped")
        self.assertFalse((self.root / "denied.txt").exists())

    def test_one_million_input_window_drops_only_old_complete_turns(self):
        agent = ExecutionAgent("test-key")
        with patch.dict(os.environ, AGENT_INPUT_BUDGET="1000000"), \
                patch.object(agent, "_completion", return_value={"content": "ok"}) as send:
            agent.reply("字" * 985000)
            agent.reply("next" * 15000)
        messages = send.call_args.args[0]
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertEqual(messages[-1]["content"], "next" * 15000)
