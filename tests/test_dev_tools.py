import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from chat_agent import dev_tools as dev
from chat_agent.safe_tools import Approval, ToolError


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for folder in ("chat_agent/table_tools", "tests"):
            (self.root / folder).mkdir(parents=True)
        self.relative = "chat_agent/feature_example.py"
        self.target = self.root / self.relative
        self.approve = Mock(return_value=True)


class EditCodeTests(WorkspaceCase):
    def test_external_page_and_svg_require_full_approval(self):
        for name, code in (("index.html", "<html>"+"a"*12000+"</html>"), ("cat.svg","<svg></svg>")):
            with self.subTest(name=name):
                def reject(request):
                    self.assertIn(code,request.effect)
                    return False
                result = dev.write_code(name,code,approve=reject,root=self.root,policy="workspace")
                self.assertEqual(result["status"],"denied")
                self.assertFalse((self.root/name).exists())
                dev.write_code(name,code,approve=self.approve,root=self.root,policy="workspace")
                self.assertEqual((self.root/name).read_text(),code)

    def test_write_code_requires_approval_and_never_overwrites(self):
        from chat_agent.tool_registry import REGISTRY, ToolContext
        from chat_agent.capabilities import receipt
        from chat_agent.execution_runtime import READ_ONLY
        from test_agent import named_call
        ctx = ToolContext("test-key",self.root,self.approve,"project","新建代码",{},None)
        call = named_call("w","write_code",path=self.relative,content="VALUE = 1\n")
        self.assertNotIn("write_code",READ_ONLY)
        self.approve.side_effect = [False,True]
        self.assertEqual(REGISTRY.execute(call,ctx)["status"],"denied")
        self.assertFalse(self.target.exists())
        result = REGISTRY.execute(call,ctx)
        self.assertEqual(result["action"],"write_code")
        self.assertEqual(self.approve.call_args.args[0].action,"write_code")
        self.assertIn("+VALUE = 1",self.approve.call_args.args[0].effect)
        self.assertEqual(receipt("write_code",result,self.root)["kind"],"file")
        self.assertIn("error",REGISTRY.execute(call,ctx))
        self.assertEqual(self.target.read_text(),"VALUE = 1\n")
        self.assertEqual(self.approve.call_count,2)

    def test_write_code_rechecks_after_approval(self):
        def concurrent_creation(request):
            self.target.write_text("original")
            return True
        with self.assertRaises(ToolError):
            dev.write_code(self.relative,"new",approve=concurrent_creation,root=self.root)
        self.assertEqual(self.target.read_text(),"original")
        for name in ("../outside.py","chat_agent/agent.py"):
            with self.assertRaises(ToolError):
                dev.write_code(name,"new",approve=self.approve,root=self.root)
        self.approve.assert_not_called()

    def test_each_call_requires_its_own_explicit_approval_with_exact_diff(self):
        self.assertEqual(dev.edit_code(self.relative, new_text="VALUE = 1\n", root=self.root)["status"], "denied")
        self.approve.side_effect = [False, True, 1, True]
        self.assertEqual(dev.edit_code(self.relative, new_text="VALUE = 1\n", approve=self.approve, root=self.root)["status"], "denied")
        self.assertFalse(self.target.exists())
        result = dev.edit_code(self.relative, new_text="VALUE = 1\n", approve=self.approve, root=self.root)
        self.assertEqual(result, {"status": "created", "path": self.relative, "action": "edit_code"})
        request = self.approve.call_args.args[0]
        self.assertIsInstance(request, Approval)
        self.assertEqual(Path(request.path), self.target)
        self.assertIn("--- /dev/null\n+++ b/chat_agent/feature_example.py", request.effect)
        self.assertIn("+VALUE = 1\n", request.effect)
        self.assertEqual(dev.edit_code(self.relative, "VALUE = 1", "VALUE = 2", approve=self.approve, root=self.root)["status"], "denied")
        self.assertEqual(self.target.read_bytes(), b"VALUE = 1\n")
        result = dev.edit_code(self.relative, "VALUE = 1", "VALUE = 2", approve=self.approve, root=self.root)
        self.assertEqual(result["status"], "updated")
        self.assertIn("-VALUE = 1\n+VALUE = 2\n", self.approve.call_args.args[0].effect)
        self.assertEqual(self.target.read_bytes(), b"VALUE = 2\n")
        self.assertEqual(self.approve.call_count, 4)

    def test_old_text_none_is_only_create_and_replacements_are_literal_unique(self):
        self.target.write_bytes(b"aaa\nvalue=4\r\n")
        for old_text, new_text in ((None, "x"), ("", "x"), ("aa", "x"), ("VALUE", "x"), ("value=4\n", "x")):
            with self.subTest(old_text=old_text), self.assertRaises(ToolError):
                dev.edit_code(self.relative, old_text, new_text, approve=self.approve, root=self.root)
        self.approve.assert_not_called()
        dev.edit_code(self.relative, "value=4", "value=5", approve=self.approve, root=self.root)
        self.assertEqual(self.target.read_bytes(), b"aaa\nvalue=5\r\n")
        self.assertIn("CRLF", self.approve.call_args.args[0].effect)
        dev.edit_code(self.relative, "aaa\n", "", approve=self.approve, root=self.root)
        self.assertEqual(self.target.read_bytes(), b"value=5\r\n")

    def test_rejects_sensitive_paths_controls_secrets_and_over_limit_diff(self):
        paths = ("chat_agent/AGENT.PY", "chat_agent/safe_tools.py", "chat_agent/dev_tools.py", "chat_agent/web.py",
                 "chat_agent/__main__.py", "chat_agent/__init__.py", "chat_agent/memory.py", "chat_agent/web_fetch.py",
                 "chat_agent/web_static/app.js", "chat_agent/table_tools/__init__.py", "chat_agent/table_tools/haojiao.py",
                 "chat_agent/json.py", "tests/test_example.py:extra", "tests/../test_example.py", ".env",
                 "tests/nested/test_n.py", "tests/test_token.py", "tests/test_x.py.")
        for path in paths:
            with self.subTest(path=path), self.assertRaises(ToolError):
                dev.edit_code(path, new_text="print(1)\n", approve=self.approve, root=self.root)
        for text in ("# fake-local-material\n", "\x1b[31mred", "bad\u202e", "x" * dev._MAX_APPROVAL_CHARS):
            with self.subTest(text=text[:20]), self.assertRaises(ToolError):
                dev.edit_code(self.relative, new_text=text, secret="fake-local-material", approve=self.approve, root=self.root)
        self.target.write_bytes(b'# password = "fake-local-material"\nVALUE = 1\n')
        with self.assertRaisesRegex(ToolError, "凭据"):
            dev.edit_code(self.relative, "VALUE = 1", "VALUE = 2", approve=self.approve, root=self.root)
        self.approve.assert_not_called()

    def test_permission_failure_after_approval_explains_the_sandbox(self):
        (self.root / "2-1/2026/晋升赛").mkdir(parents=True)
        with patch("pathlib.Path.open", side_effect=PermissionError):
            with self.assertRaisesRegex(ToolError, "写权限"):
                dev.edit_code("2-1/2026/晋升赛/brief.json", new_text="{}\n",
                              approve=self.approve, root=self.root, policy="workspace")

    def test_workspace_policy_creates_nested_json_configs(self):
        (self.root / "2-1/2026/晋升赛").mkdir(parents=True)
        result = dev.edit_code("2-1/2026/晋升赛/brief.json", new_text='{"version": 1}\n',
                               approve=self.approve, root=self.root, policy="workspace")
        self.assertEqual(result["status"], "created")
        self.assertTrue((self.root / "2-1/2026/晋升赛/brief.json").is_file())
        self.assertIn("brief.json", dev.EDIT_TOOL["function"]["description"])

    def test_workspace_policy_edits_text_files_outside_the_project_scope(self):
        target = self.root / "notes.md"
        result = dev.edit_code("notes.md", new_text="# 会议记录\n", approve=self.approve, root=self.root, policy="workspace")
        self.assertEqual(result, {"status": "created", "path": "notes.md", "action": "edit_code"})
        self.assertEqual(target.read_bytes(), b"# \xe4\xbc\x9a\xe8\xae\xae\xe8\xae\xb0\xe5\xbd\x95\n")
        request = self.approve.call_args.args[0]
        self.assertEqual(Path(request.path), target)
        # 默认策略仍应拒绝开发源码范围之外的文件。
        with self.assertRaisesRegex(ToolError, "仅允许修改"):
            dev.edit_code("notes.md", "会议", "记录", approve=self.approve, root=self.root)
        # 工作区内只允许编辑文本文件，隐藏路径和凭据路径仍受限制。
        for path in ("photo.png", ".env", "memory/notes.md", "../outside.md"):
            with self.subTest(path=path), self.assertRaises(ToolError):
                dev.edit_code(path, new_text="x", approve=self.approve, root=self.root, policy="workspace")

    def test_stale_edit_is_rejected_and_creation_never_overwrites(self):
        self.target.write_bytes(b"VALUE = 1\n")

        def changed(request):
            Path(request.path).write_bytes(b"VALUE = 3\n")
            return True

        with self.assertRaisesRegex(ToolError, "已改变"):
            dev.edit_code(self.relative, "VALUE = 1", "VALUE = 2", approve=changed, root=self.root)
        self.assertEqual(self.target.read_bytes(), b"VALUE = 3\n")
        relative = "tests/test_concurrent.py"
        with self.assertRaisesRegex(ToolError, "已经存在"):
            dev.edit_code(relative, new_text="VALUE = 2\n", approve=changed, root=self.root)
        self.assertEqual((self.root / relative).read_bytes(), b"VALUE = 3\n")

    def test_directory_swap_after_approval_is_rejected(self):
        def change_parent(_):
            (self.root / "tests").rename(self.root / "retired")
            (self.root / "tests").mkdir()
            return True

        with self.assertRaisesRegex(ToolError, "路径发生变化"):
            dev.edit_code("tests/test_new.py", new_text="VALUE = 1\n", approve=change_parent, root=self.root)
        self.assertFalse((self.root / "tests/test_new.py").exists())

    def test_failed_atomic_replace_leaves_original_and_cleans_staging_file(self):
        self.target.write_bytes(b"VALUE = 1\n")
        with patch("chat_agent.dev_tools.os.replace", side_effect=PermissionError), self.assertRaises(ToolError):
            dev.edit_code(self.relative, "VALUE = 1", "VALUE = 2", approve=self.approve, root=self.root)
        self.assertEqual(self.target.read_bytes(), b"VALUE = 1\n")
        self.assertEqual(list(self.target.parent.glob(".agent-edit-*")), [])

    def test_hardlinks_are_not_editable(self):
        private_file = self.root / ".private"
        private_file.write_bytes(b"VALUE = 1\n")
        try:
            os.link(private_file, self.target)
        except OSError:
            self.skipTest("filesystem does not permit local hardlinks")
        with self.assertRaisesRegex(ToolError, "链接"):
            dev.edit_code(self.relative, "VALUE = 1", "VALUE = 2", approve=self.approve, root=self.root)
        self.approve.assert_not_called()
        self.assertEqual(private_file.read_bytes(), b"VALUE = 1\n")

    def test_symbolic_link_is_rejected_before_or_after_approval(self):
        private_file = self.root / ".private"
        private_file.write_bytes(b"VALUE = 1\n")
        try:
            self.target.symlink_to(private_file)
        except OSError:
            self.skipTest("filesystem does not permit local symlinks")
        with self.assertRaisesRegex(ToolError, "符号链接"):
            dev.edit_code(self.relative, "VALUE = 1", "VALUE = 2", approve=self.approve, root=self.root)
        self.approve.assert_not_called()
        self.target.unlink()
        self.target.write_bytes(b"VALUE = 1\n")

        def swap(_):
            self.target.unlink()
            self.target.symlink_to(private_file)
            return True

        with self.assertRaisesRegex(ToolError, "符号链接"):
            dev.edit_code(self.relative, "VALUE = 1", "VALUE = 2", approve=swap, root=self.root)
        self.assertEqual(private_file.read_bytes(), b"VALUE = 1\n")


class ProjectTestRunnerTests(WorkspaceCase):
    def test_schemas_do_not_expose_sensitive_options(self):
        edit = dev.EDIT_TOOL["function"]
        self.assertEqual(edit["name"], "edit_code")
        self.assertEqual(set(edit["parameters"]["properties"]), {"path", "old_text", "new_text"})
        self.assertFalse(edit["parameters"]["additionalProperties"])
        runner = dev.TEST_TOOL["function"]
        self.assertEqual(runner["name"], "run_project_tests")
        self.assertEqual(runner["parameters"]["properties"], {})
        self.assertFalse(runner["parameters"]["additionalProperties"])

    @patch("chat_agent.dev_tools.subprocess.Popen")
    def test_rejects_no_callback_early_and_requires_explicit_per_call_confirmation(self, runner):
        nonexistent = self.root / "missing"
        self.assertEqual(dev.run_project_tests(root=nonexistent)["status"], "denied")
        self.approve.side_effect = [False, 1]
        for _ in range(2):
            self.assertEqual(dev.run_project_tests(root=self.root, approve=self.approve)["status"], "denied")
        request = self.approve.call_args.args[0]
        self.assertEqual(request.action, "run_project_tests")
        self.assertEqual(Path(request.path), self.root / "tests")
        self.assertIn("unittest discover -s tests", request.effect)
        self.assertIn("操作系统权限", request.effect)
        self.assertIn("不在隔离沙箱", request.effect)
        self.assertEqual(self.approve.call_count, 2)
        runner.assert_not_called()

    @patch("chat_agent.dev_tools.subprocess.Popen")
    def test_approval_rechecks_source_manifest_before_running(self, runner):
        test = self.root / "tests/test_example.py"
        test.write_bytes(b"VALUE = 1\n")

        def changed(_):
            test.write_bytes(b"VALUE = 2\n")
            return True

        with self.assertRaisesRegex(ToolError, "源码已改变"):
            dev.run_project_tests(root=self.root, approve=changed)
        runner.assert_not_called()

    @patch("chat_agent.dev_tools.subprocess.Popen")
    def test_fixed_command_drops_environment_and_scrubs_and_bounds_output(self, runner):
        process = Mock()
        process.wait.return_value = 1
        process.poll.return_value = 1

        def start(argv, **kwargs):
            kwargs["stdout"].write(b"bad\x1b\nBearer abcdefghijk\nfake-local-key\n" + b"z\n" * 2000)
            kwargs["stdout"].flush()
            return process

        runner.side_effect = start
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fake-local-key", "PATH": "ignored", "PYTHONPATH": "ignored"}):
            result = dev.run_project_tests(root=self.root, approve=self.approve, secret="fake-local-key")
        argv = runner.call_args.args[0]
        options = runner.call_args.kwargs
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1:6], ["-I", "-S", "-B", "-u", "-c"])
        self.assertEqual(argv[-3:], ["discover", "-s", "tests"])
        self.assertEqual(Path(options["cwd"]), self.root)
        self.assertFalse(options["shell"])
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(set(options["env"]) - {"SYSTEMROOT", "WINDIR"}, set())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["returncode"], 1)
        for sensitive in ("\x1b", "abcdefghijk", "fake-local-key"):
            self.assertNotIn(sensitive, result["output"])
        self.assertIn("[已隐藏凭据]", result["output"])
        self.assertLessEqual(len(result["output"]), dev._MAX_OUTPUT_CHARS)
        self.assertTrue(result["truncated"])

    @patch("chat_agent.dev_tools.subprocess.Popen")
    def test_timeout_stops_direct_process(self, runner):
        process = runner.return_value
        process.wait.return_value = -1
        process.poll.return_value = -1
        with patch.object(dev, "_TEST_TIMEOUT", 0):
            result = dev.run_project_tests(root=self.root, approve=self.approve)
        self.assertEqual(result["status"], "timeout")
        process.kill.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=5)

    @patch("chat_agent.dev_tools.subprocess.Popen")
    def test_capture_limit_stops_process_and_drops_partial_secret(self, runner):
        process = Mock()
        process.wait.return_value = -1
        process.poll.return_value = -1

        def start(argv, **kwargs):
            kwargs["stdout"].write(b"first\n" + b"a" * (dev._MAX_CAPTURE_BYTES - 9) + b"credential-value\n")
            kwargs["stdout"].flush()
            return process

        runner.side_effect = start
        result = dev.run_project_tests(root=self.root, approve=self.approve, secret="credential-value")
        process.kill.assert_called_once_with()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["output"], "first\n")
        self.assertTrue(result["truncated"])
