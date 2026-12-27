import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from chat_agent.agent import ExecutionAgent
from chat_agent.safe_tools import ToolError, clean_output, read_local_file, run_cli
from chat_agent.web_search import SEARCH_URL, web_search


class LocalToolTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "资料.txt").write_text("第一行\n第二行\n第三行\n", encoding="utf-8")

    def test_reads_requested_lines_but_blocks_outside_and_private_paths(self):
        result = read_local_file("资料.txt", 2, 1, root=self.root)
        self.assertEqual(result["content"], "第二行")
        self.assertTrue(result["truncated"])
        for path in ("../README.md", r"C:\Windows\win.ini", r"\\server\file.txt", ".env", "memory/INDEX.md", "token.txt", "资料.txt:stream"):
            with self.subTest(path=path), self.assertRaises(ToolError):
                read_local_file(path, root=self.root)

    def test_filters_sensitive_files_and_terminal_controls(self):
        (self.root / "notes.md").write_text('password = "not-a-real-secret"', encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "凭据"):
            read_local_file("notes.md", root=self.root)
        result = clean_output("\x1b[31mhello\u202e\nBearer fake-credential-value", max_chars=100)
        self.assertNotIn("\x1b", result)
        self.assertNotIn("\u202e", result)
        self.assertNotIn("fake-credential-value", result)

    def test_hardlinked_private_file_cannot_be_read_through_an_alias(self):
        private = self.root / ".env"
        private.write_text("local confidential material", encoding="utf-8")
        try:
            os.link(private, self.root / "alias.txt")
        except OSError:
            self.skipTest("local filesystem does not permit creating hard links")
        with self.assertRaisesRegex(ToolError, "链接"):
            read_local_file("alias.txt", root=self.root)

    def test_project_directory_listing_omits_hidden_and_memory_folders(self):
        (self.root / ".env").touch()
        (self.root / "memory").mkdir()
        result = run_cli("list_directory", root=self.root)
        self.assertEqual(result["entries"], ["资料.txt"])
        self.assertGreater(run_cli("file_info", "资料.txt", root=self.root)["size_bytes"], 0)

    def test_directory_listing_can_be_filtered_by_name(self):
        (self.root / "DRG.png").write_text("x", encoding="utf-8")
        (self.root / "NOVA.png").write_text("x", encoding="utf-8")
        self.assertEqual(run_cli("list_directory", root=self.root, filter="drg")["entries"], ["DRG.png"])
        self.assertEqual(run_cli("list_directory", root=self.root, filter="不存在")["entries"], [])
        with self.assertRaises(ToolError):
            run_cli("file_info", "资料.txt", root=self.root, filter="资料")
        with self.assertRaises(ToolError):
            run_cli("list_directory", root=self.root, filter="a\nb")
        with self.assertRaises(ToolError):
            run_cli("list_directory", root=self.root, filter="")

    def test_disallowed_cli_actions_are_never_sent_for_approval_or_execution(self):
        approve = Mock(return_value=True)
        with patch("chat_agent.safe_tools.subprocess.run") as runner:
            for action in ("remove", "powershell", "python -c", "git_version && echo", "list_directory; echo"):
                with self.subTest(action=action), self.assertRaisesRegex(ToolError, "白名单"):
                    run_cli(action, root=self.root, approve=approve)
            with self.assertRaises(ToolError):
                run_cli("python_version", path="ignored", root=self.root, approve=approve)
            runner.assert_not_called()
        approve.assert_not_called()

    def test_one_time_approval_is_required_for_each_safe_write(self):
        approve = Mock(side_effect=[False, True, True])
        self.assertEqual(run_cli("make_directory", "新目录", root=self.root)["status"], "denied")
        self.assertEqual(run_cli("make_directory", "新目录", root=self.root, approve=approve)["status"], "denied")
        self.assertFalse((self.root / "新目录").exists())
        result = run_cli("make_directory", "新目录", root=self.root, approve=approve)
        self.assertEqual(result["status"], "created")
        self.assertEqual(Path(approve.call_args.args[0].path), self.root / "新目录")
        run_cli("create_empty_file", "新目录/待办.md", root=self.root, approve=approve)
        self.assertEqual((self.root / "新目录/待办.md").stat().st_size, 0)
        for path in ("新目录/待办.md", "../逃逸.txt", "新目录/不允许运行.py"):
            with self.subTest(path=path), self.assertRaises(ToolError):
                run_cli("create_empty_file", path, root=self.root, approve=approve)
        self.assertEqual(approve.call_count, 3)

    def test_existing_target_is_not_overwritten_after_confirmation(self):
        def approve(request):
            Path(request.path).write_text("保留", encoding="utf-8")
            return True

        with self.assertRaisesRegex(ToolError, "已经存在"):
            run_cli("create_empty_file", "待办.md", root=self.root, approve=approve)
        self.assertEqual((self.root / "待办.md").read_text(encoding="utf-8"), "保留")

    def test_version_subprocess_drops_secrets_and_checks_output(self):
        good = subprocess.CompletedProcess(None, 0, b"Python 3.8.5\n", b"")
        bad = subprocess.CompletedProcess(None, 0, b"Python 3.8.5\nextra instructions", b"")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "very-private"}), patch(
            "chat_agent.safe_tools.subprocess.run", side_effect=[good, bad],
        ) as process:
            self.assertEqual(run_cli("python_version", root=self.root)["output"], "Python 3.8.5")
            self.assertFalse(process.call_args.kwargs["shell"])
            self.assertNotIn("DEEPSEEK_API_KEY", process.call_args.kwargs["env"])
            with self.assertRaisesRegex(ToolError, "输出不符合预期"):
                run_cli("python_version", root=self.root)

    def test_the_model_cannot_supply_approval(self):
        call = {"type": "function", "function": {"name": "run_cli", "arguments": json.dumps({
            "action": "create_empty_file", "path": "notes.md", "approve": True,
        })}}
        approve = Mock(return_value=True)
        result = ExecutionAgent("test-key")._run_tool(call, {}, "建空文件", approve)
        self.assertIn("error", result)
        approve.assert_not_called()


class SearchToolTests(unittest.TestCase):
    @patch("chat_agent.web_search.build_opener")
    def test_sends_query_to_official_endpoint_and_returns_only_public_results(self, transport):
        data = {"results": [
            {"title": "官方文档", "url": "https://docs.python.org/3/library/pathlib.html", "snippet": "Path library", "content": "full page"},
            {"title": "无效链接", "url": "http://127.0.0.1/", "snippet": "example"},
        ]}
        opener = transport.return_value
        opener.open.return_value = io.BytesIO(json.dumps(data, ensure_ascii=False).encode("utf-8"))
        result = web_search("test-key", "pathlib 官方文档", count=2)
        self.assertEqual(len(result["results"]), 1)
        self.assertNotIn("content", result["results"][0])
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, SEARCH_URL)
        self.assertEqual(json.loads(request.data), {"query": "pathlib 官方文档", "count": 2})

    @patch("chat_agent.web_search.build_opener")
    def test_sensitive_search_query_never_reaches_network(self, transport):
        for query in ("看看 C:/Users/admin/file.txt", "查询 http://localhost:8080/", "不要搜索 test-key", "找 token=very-private"):
            with self.subTest(query=query), self.assertRaises(ToolError):
                web_search("test-key", query)
        transport.assert_not_called()
