import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from chat_agent import __main__ as cli
from chat_agent.agent import ChatError
from chat_agent.memory import MemoryError
from chat_agent.safe_tools import Approval


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ChatCLITests(unittest.TestCase):
    def setUp(self):
        self._patch(patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key", "DEEPSEEK_MODEL": "test-model"}))
        self.store_factory = self._patch(patch.object(cli, "MemoryStore"))
        self.store = self.store_factory.return_value
        self.store.list_sessions.return_value = []
        self.store.create_session.return_value = SimpleNamespace(id="01")
        self.agent_factory = self._patch(patch.object(cli, "ChatAgent"))

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def run_cli(self, inputs, *, expected_code=0, stdout=None):
        if stdout is None:
            stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("sys.stdout", stdout), patch("sys.stderr", stderr), \
                patch("builtins.input", side_effect=inputs):
            self.assertEqual(cli.main(), expected_code)
        return stdout.getvalue(), stderr.getvalue()

    def test_lists_sessions_without_creating_or_opening_any(self):
        self.store.list_sessions.return_value = [
            {"id": "07", "title": "赛事统计", "updated_at": "2026-12-01", "status": "active"},
            {"id": "08", "title": "随便聊聊", "updated_at": "2026-12-02"},
        ]

        stdout, stderr = self.run_cli(["/sessions", "不先选会话", "/exit"])

        self.assertEqual(stdout.count("已保存的会话："), 2)
        self.assertIn("会话:07  赛事统计 · 2026-12-01 · active", stdout)
        self.assertIn("会话:08  随便聊聊 · 2026-12-02", stdout)
        self.assertIn("/new 新建会话", stdout)
        self.assertEqual(stderr, "")
        self.assertEqual(self.store.mock_calls, [call.list_sessions(), call.list_sessions()])
        self.agent_factory.assert_not_called()

    def test_resumes_and_switches_sessions_and_reset_starts_a_new_session(self):
        old = SimpleNamespace(id="01")
        other = SimpleNamespace(id="09")
        reset = SimpleNamespace(id="10")
        new = SimpleNamespace(id="11")
        self.store.open_session.side_effect = [old, other]
        self.store.create_session.side_effect = [reset, new]
        agents = [Mock() for _ in (old, other, reset, new)]
        self.agent_factory.side_effect = agents

        stdout, stderr = self.run_cli([
            "会话:01", "第一条", "会话：09", "第二条", "/reset", "第三条", "/new", "第四条", "/exit",
        ])

        self.assertEqual(stderr, "")
        for message in ("已打开会话:01。", "已打开会话:09。", "已新建会话:10。", "已新建会话:11。"):
            self.assertIn(message, stdout)
        self.assertEqual(self.store.mock_calls, [
            call.list_sessions(), call.open_session("01"), call.open_session("09"),
            call.create_session(), call.create_session(),
        ])
        self.assertEqual(self.agent_factory.call_args_list, [
            call("test-key", "test-model", session=session) for session in (old, other, reset, new)
        ])
        for agent, text in zip(agents, ("第一条", "第二条", "第三条", "第四条")):
            self.assertEqual(agent.reply.call_count, 1)
            self.assertEqual(agent.reply.call_args[0], (text,))
            agent.reset.assert_not_called()

    def test_selection_errors_allow_retry_and_keep_current_session(self):
        self.store.list_sessions.side_effect = MemoryError("清单不可读")
        self.store.open_session.side_effect = MemoryError("会话不存在")
        self.store.create_session.side_effect = [MemoryError("存储只读"), SimpleNamespace(id="01")]
        agent = self.agent_factory.return_value

        stdout, stderr = self.run_cli([
            "会话:99", "new", "new", "会话：", "会话：99", "继续聊天", "/exit",
        ])

        self.assertIn("请指定会话编号", stdout)
        self.assertIn("已新建会话:01。", stdout)
        self.assertEqual(stderr, "无法列出会话：清单不可读\n无法选择会话：会话不存在\n"
                                 "无法选择会话：存储只读\n无法选择会话：会话不存在\n")
        self.agent_factory.assert_called_once_with("test-key", "test-model", session=SimpleNamespace(id="01"))
        self.assertEqual(agent.reply.call_count, 1)
        self.assertEqual(agent.reply.call_args[0], ("继续聊天",))

    def test_gives_friendly_error_if_store_cannot_initialize(self):
        self.store_factory.side_effect = MemoryError("存储路径无效")

        stdout, stderr = self.run_cli([], expected_code=1)

        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "无法打开会话存储：存储路径无效\n")
        self.agent_factory.assert_not_called()

    def test_interactive_cli_approval_accepts_only_exact_yes(self):
        request = Approval("create_empty_file", r"C:\workspace\notes.md", "新建空文件")
        statuses = []

        def reply(text, on_chunk, on_notice, on_approve):
            on_chunk("处理中")
            statuses.append(on_approve(request))

        self.agent_factory.return_value.reply.side_effect = reply
        with patch.object(sys.stdin, "isatty", return_value=True):
            stdout, stderr = self.run_cli(["", "第一条", "", "第二条", "yes", "第三条", "YES", "/exit"])
        self.assertEqual(statuses, [False, False, True])
        self.assertEqual(stdout.count("[本地 CLI 审批]"), 3)
        self.assertIn("目标：" + request.path, stdout)
        self.assertEqual(stderr, "")

    def test_piped_input_is_not_a_cli_approval(self):
        request = Approval("make_directory", r"C:\workspace\new", "创建目录")
        statuses = []
        self.agent_factory.return_value.reply.side_effect = lambda text, **hooks: statuses.append(hooks["on_approve"](request))
        with patch.object(sys.stdin, "isatty", return_value=False):
            stdout, stderr = self.run_cli(["", "建目录", "/exit"])
        self.assertEqual(statuses, [False])
        self.assertNotIn("[本地 CLI 审批]", stdout)
        self.assertEqual(stderr, "")

    def test_prints_chunks_immediately_and_recovers_from_stream_error(self):
        class Terminal(io.StringIO):
            def __init__(self):
                super().__init__()
                self.flushed = ""

            def flush(self):
                self.flushed = self.getvalue()

        terminal = Terminal()

        def reply(text, on_chunk, on_notice, on_approve):
            on_chunk("第一段")
            self.assertTrue(terminal.flushed.endswith("十一agent：第一段"))
            if text == "中断":
                raise ChatError("连接断开")
            if text == "保存失败":
                raise MemoryError("保存失败，请重试")
            on_notice("已写入目标。")
            on_chunk("第二段")
            self.assertTrue(terminal.flushed.endswith("十一agent：第一段第二段"))
            return "第一段第二段"

        self.agent_factory.return_value.reply.side_effect = reply
        stdout, stderr = self.run_cli(["", "中断", "保存失败", "正常", "/exit"], stdout=terminal)

        self.store.create_session.assert_called_once_with()
        self.assertTrue(stdout.endswith("十一agent：第一段\n十一agent：第一段\n十一agent：第一段第二段\n已写入目标。\n\n"))
        self.assertEqual(stderr, "错误：连接断开\n错误：保存失败，请重试\n")


class ChatCLIEntryPointTests(unittest.TestCase):
    def test_module_and_direct_file_entry_points(self):
        env = dict(os.environ, DEEPSEEK_API_KEY="test-key", PYTHONIOENCODING="utf-8")
        for args in (("-m", "chat_agent"), ("chat_agent/__main__.py",)):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-B", *args],
                    cwd=PROJECT_ROOT,
                    env=env,
                    input="/sessions\n/exit\n",
                    capture_output=True,
                    encoding="utf-8",
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("请选择会话（回车或 /new 新建，例：会话:01 续聊）", result.stdout)
                self.assertNotIn("已新建会话:", result.stdout)
                self.assertEqual(result.stderr, "")
