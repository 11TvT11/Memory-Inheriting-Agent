import http.client
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_agent.agent import ChatAgent
from chat_agent.memory import MemoryStore
from chat_agent.safe_tools import Approval
from chat_agent.web import HOST, WebServer


class SampleAgent:
    def __init__(self, api_key, model, session):
        self.session = session

    def reply(self, text, *, on_chunk, on_notice, on_approve, on_tool=None):
        on_chunk("第一段")
        if text == "工具测试":
            on_tool({"name": "read_local_file", "verb": "读取文件", "target": "README.md",
                     "status": "ok", "detail": "", "phase": "start"})
            on_tool({"name": "read_local_file", "verb": "读取文件", "target": "README.md",
                     "status": "ok", "detail": "", "phase": "end"})
            answer = "已读取。"
            on_chunk(answer[3:])
            self.session.save_turn(self.session.snapshot().last_turn, [
                {"role": "user", "content": text},
                {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "read_local_file", "arguments": json.dumps({"path": "README.md"})},
                }]},
                {"role": "tool", "tool_call_id": "call_1",
                 "content": json.dumps({"path": "README.md", "text": "不应出现在历史里的正文"})},
                {"role": "assistant", "content": answer},
            ])
            return answer
        if text == "审批测试":
            approved = on_approve(Approval("create_empty_file", "notes.md", "新建空文件"))
            answer = "第一段：" + ("通过" if approved else "拒绝")
            on_chunk(answer[3:])
        else:
            answer = "第一段，第二段。"
            on_chunk("，第二段。")
        self.session.save_turn(self.session.snapshot().last_turn, [
            {"role": "user", "content": text},
            {"role": "assistant", "content": None, "tool_calls": []},
            {"role": "tool", "content": "not visible in the web transcript"},
            {"role": "assistant", "content": answer},
        ])
        on_notice("示例通知")
        return answer


class WebTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.store = MemoryStore(Path(directory.name) / "memory")
        self.server = WebServer(0, self.store, "test-key", agent_factory=SampleAgent)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_second_server_cannot_share_active_port(self):
        with self.assertRaises(OSError):
            with WebServer(self.server.server_port, self.store, "test-key"):
                pass

    def request(self, method, path, data=None, *, auth=True, extra=None):
        connection = http.client.HTTPConnection(HOST, self.server.server_port, timeout=4)
        self.addCleanup(connection.close)
        headers = {"X-Agent-Token": self.server.token} if auth else {}
        if method == "POST":
            headers.update({"Content-Type": "application/json", "Origin": self.server.origin})
        headers.update(extra or {})
        body = json.dumps(data).encode() if data is not None else None
        connection.request(method, path, body=body, headers=headers)
        return connection.getresponse()

    def read_json(self, method, path, data=None, **kwargs):
        response = self.request(method, path, data, **kwargs)
        return response.status, json.load(response)

    def create(self):
        status, data = self.read_json("POST", "/api/sessions", {})
        self.assertEqual(status, 201)
        return data["session"]["id"]

    def test_live_context_and_saved_session_usage_match(self):
        self.server.agent_factory = ChatAgent
        path = "/api/sessions/" + self.create()
        with patch.object(ChatAgent, "_completion", return_value={"content": "完成", "usage": {
                "prompt_tokens": 100, "completion_tokens": 12, "prompt_cache_hit_tokens": 64}}):
            events = list(map(json.loads, self.request("POST", path + "/chat", {"text": "测试"})))
        stats = [event for event in events if event["type"] == "stats"]
        self.assertEqual([s["active"] for s in stats], [True, False, False])
        self.assertEqual(stats[-1]["category"], "end")
        self.assertEqual(stats[-1]["cached_tokens"], 64)
        self.assertEqual(stats[-1]["output_tokens"], 12)
        totals = self.read_json("GET", path)[1]["session_totals"]
        self.assertEqual(totals, stats[-1]["session_totals"])
        self.assertEqual((totals["runs"], totals["input_tokens"], totals["cached_tokens"]), (1,100,64))
        usage = [event for event in events if event["type"] == "context"]
        self.assertEqual([item["phase"] for item in usage], ["ready", "idle"])
        self.assertGreater(usage[0]["used"], 0)
        self.assertEqual(self.read_json("GET", path)[1]["context"]["used"], usage[-1]["used"])
        self.assertEqual(self.read_json("POST", path + "/stop", {"run": usage[0]["run"]})[0], 409)

    def test_stop_only_affects_current_run(self):
        self.server.agent_factory = ChatAgent
        path = "/api/sessions/" + self.create()
        release = threading.Event()

        def wait(*args):
            release.wait(3)
            return {"content": "不应提交"}

        with patch.object(ChatAgent, "_completion", side_effect=wait):
            stream = self.request("POST", path + "/chat", {"text": "开始"})
            self.assertEqual(json.loads(stream.readline())["type"], "ping")
            run = json.loads(stream.readline())["run"]
            try:
                self.assertEqual(self.read_json("POST", path + "/stop", {"run": "old"})[0], 409)
                self.assertEqual(self.read_json("POST", path + "/stop", {"run": run}, auth=False)[0], 403)
                self.assertEqual(self.read_json("POST", path + "/stop", {"run": run})[0], 200)
            finally:
                release.set()
            remaining = list(map(json.loads, stream))
            self.assertIn("已停止", remaining[-1]["text"])
            self.assertEqual(remaining[-2]["category"], "end")
        self.assertEqual(self.read_json("GET", path)[1]["messages"], [])

    def test_static_page_provisions_token_but_never_api_key(self):
        response = self.request("GET", "/", auth=False)
        self.assertEqual(response.status, 200)
        body = response.read().decode()
        self.assertIn(self.server.token, body)
        self.assertNotIn("test-key", body)
        self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
        for asset in ("/styles.css", "/app.js"):
            response = self.request("GET", asset, auth=False)
            self.assertEqual(response.status, 200)
            self.assertTrue(response.read())
        self.assertEqual(self.read_json("GET", "/.env")[0], 404)

    def test_api_checks_token_host_and_same_origin(self):
        self.assertEqual(self.read_json("GET", "/api/sessions", auth=False)[0], 403)
        self.assertEqual(self.read_json("POST", "/api/sessions", {}, extra={"Origin": "https://example.com"})[0], 403)
        self.assertEqual(self.read_json("POST", "/api/sessions", {}, extra={"X-Agent-Token": "wrong"})[0], 403)
        self.assertEqual(self.read_json("GET", "/api/sessions", extra={"Host": "example.com"})[0], 403)
        self.assertEqual(self.read_json("GET", "/api/sessions", extra={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.read_json("GET", "/api/sessions")[1]["sessions"], [])

    def test_new_chat_streams_and_history_only_includes_visible_messages(self):
        first, second = self.create(), self.create()
        self.assertNotEqual(first, second)
        response = self.request("POST", f"/api/sessions/{first}/chat", {"text": "你好"})
        self.assertEqual(response.status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("application/x-ndjson"))
        self.assertEqual(json.loads(response.readline())["type"], "ping")
        self.assertEqual(json.loads(response.readline()), {"type": "chunk", "text": "第一段"})
        self.assertEqual([line["type"] for line in map(json.loads, response)], ["chunk", "notice", "done"])
        status, data = self.read_json("GET", f"/api/sessions/{first}")
        self.assertEqual(status, 200)
        self.assertEqual(data["messages"], [{"role": "user", "content": "你好"},
                                            {"role": "assistant", "content": "第一段，第二段。"}])
        self.assertEqual(self.read_json("GET", f"/api/sessions/{second}")[1]["messages"], [])
        self.assertEqual(self.read_json("GET", "/api/sessions/99")[0], 404)

    def test_tool_activity_streams_one_collapsed_line_and_survives_reload(self):
        session = self.create()
        response = self.request("POST", f"/api/sessions/{session}/chat", {"text": "工具测试"})
        events = list(map(json.loads, response))
        self.assertEqual(events[0], {"type": "ping"})
        self.assertEqual(events[1], {"type": "chunk", "text": "第一段"})
        self.assertEqual([(event["type"], event.get("phase")) for event in events[2:4]],
                         [("tool", "start"), ("tool", "end")])
        self.assertEqual({(event["verb"], event["target"], event["status"]) for event in events[2:4]},
                         {("读取文件", "README.md", "ok")})
        self.assertEqual(events[-1], {"type": "done", "text": "已读取。"})
        history = self.read_json("GET", f"/api/sessions/{session}")[1]["messages"]
        self.assertEqual(history, [
            {"role": "user", "content": "工具测试"},
            {"role": "assistant", "content": "已读取。",
             "tools": [{"name": "read_local_file", "verb": "读取文件", "target": "README.md",
                        "status": "ok", "detail": ""}]},
        ])
        self.assertNotIn("不应出现在历史里的正文", json.dumps(history, ensure_ascii=False))

    def test_approval_requires_one_explicit_authenticated_decision(self):
        session = self.create()
        for approve in (False, True):
            response = self.request("POST", f"/api/sessions/{session}/chat", {"text": "审批测试"})
            self.assertEqual(json.loads(response.readline())["type"], "ping")
            self.assertEqual(json.loads(response.readline())["type"], "chunk")
            request = json.loads(response.readline())
            self.assertEqual(request["type"], "approval")
            path = f"/api/approvals/{request['id']}"
            self.assertEqual(self.read_json("POST", path, {"approved": True}, auth=False)[0], 403)
            self.assertEqual(self.read_json("POST", path, {"approved": "YES"})[0], 404)
            self.assertEqual(self.read_json("POST", f"/api/sessions/{session}/chat", {"text": "同时发送"})[0], 409)
            # 等待审批时只锁当前会话，其他会话仍可创建。
            self.assertEqual(self.read_json("POST", "/api/sessions", {})[0], 201)
            self.assertEqual(self.read_json("POST", path, {"approved": approve}), (200, {"ok": True}))
            lines = list(map(json.loads, response))
            self.assertEqual(lines[-1]["text"], "第一段：" + ("通过" if approve else "拒绝"))
            self.assertEqual(self.read_json("POST", path, {"approved": True})[0], 409)

    def test_expired_approval_is_denied_and_not_reusable(self):
        session = self.create()
        with patch("chat_agent.web.APPROVAL_SECONDS", 0):
            response = self.request("POST", f"/api/sessions/{session}/chat", {"text": "审批测试"})
            lines = list(map(json.loads, response))
        ticket = next(event["id"] for event in lines if event["type"] == "approval")
        self.assertIn({"type": "approval_expired", "id": ticket}, lines)
        self.assertEqual(lines[-1]["text"], "第一段：拒绝")
        self.assertEqual(self.read_json("POST", f"/api/approvals/{ticket}", {"approved": True})[0], 409)

    def test_branch_and_delete_require_authorization_and_do_not_mutate_source(self):
        source = self.create()
        path = f"/api/sessions/{source}"
        list(map(json.loads, self.request("POST", path + "/chat", {"text": "原来的问题"})))
        self.assertEqual(self.read_json("POST", path + "/branch", {}, auth=False)[0], 403)
        self.assertEqual(self.read_json("POST", path + "/delete", {"confirm": 1})[0], 400)
        self.assertEqual(self.read_json("POST", path + "/delete", {"confirm": True}, extra={"Origin": "https://example.com"})[0], 403)
        status, branch = self.read_json("POST", path + "/branch", {})
        self.assertEqual(status, 201)
        self.assertEqual(branch["session"]["parent_id"], source)
        self.assertEqual(branch["messages"][0]["content"], "原来的问题")
        self.assertEqual(self.read_json("POST", path + "/delete", {"confirm": True}), (200, {"ok": True}))
        self.assertEqual(self.read_json("GET", path)[0], 404)
        self.assertEqual(self.read_json("POST", path + "/chat", {"text": "不会保存"})[0], 404)
        self.assertEqual(self.read_json("GET", "/api/sessions/" + branch["session"]["id"])[1]["messages"], branch["messages"])

    def _workspace(self, name="project"):
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / name
        path.mkdir()
        return path

    def test_session_name_and_workspace_can_be_chosen_at_creation_and_changed_later(self):
        first, second = self._workspace("alpha"), self._workspace("beta")
        status, data = self.read_json("POST", "/api/sessions", {"title": "赛程整理", "workspace": str(first)})
        self.assertEqual(status, 201)
        info = data["session"]
        self.assertEqual(info["title"], "赛程整理")
        self.assertEqual(info["workspace"], str(first.resolve()))
        listing = self.read_json("GET", "/api/sessions")[1]
        self.assertEqual(listing["sessions"][0]["workspace"], str(first.resolve()))
        self.assertEqual(listing["default_workspace"], str(Path(__file__).resolve().parents[1]))

        path = f"/api/sessions/{info['id']}/settings"
        status, data = self.read_json("POST", path, {"title": "改名后的会话"})
        self.assertEqual(status, 200)
        self.assertEqual(data["session"]["title"], "改名后的会话")
        self.assertEqual(data["session"]["workspace"], str(first.resolve()))
        status, data = self.read_json("POST", path, {"workspace": str(second)})
        self.assertEqual(status, 200)
        self.assertEqual(data["session"]["workspace"], str(second.resolve()))
        self.assertEqual(data["session"]["title"], "改名后的会话")
        self.assertEqual(self.read_json("GET", f"/api/sessions/{info['id']}")[1]["session"]["workspace"], str(second.resolve()))
        self.assertEqual(self.read_json("POST", path, {"title": "  "})[1]["session"]["title"], "")

    def test_workspace_must_be_an_existing_absolute_directory(self):
        session = self.create()
        file = self._workspace("file-host") / "note.txt"
        file.write_text("x", encoding="utf-8")
        for workspace in ("relative/dir", str(file.parent / "missing"), str(file)):
            with self.subTest(workspace=workspace):
                status, data = self.read_json("POST", "/api/sessions", {"workspace": workspace})
                self.assertEqual(status, 400)
                self.assertIn("工作区", data["error"])
                self.assertEqual(self.read_json("POST", f"/api/sessions/{session}/settings", {"workspace": workspace})[0], 400)
        self.assertEqual(self.read_json("POST", "/api/sessions", {"workspace": ""})[1]["session"]["workspace"],
                         str(Path(__file__).resolve().parents[1]))
        self.assertEqual(self.read_json("GET", "/api/sessions/99")[0], 404)

    def test_workspace_endpoint_validates_a_path_without_creating_a_session(self):
        workspace = self._workspace("checked")
        status, data = self.read_json("POST", "/api/workspace", {"workspace": str(workspace)})
        self.assertEqual((status, data), (200, {"workspace": str(workspace.resolve())}))
        self.assertEqual(self.read_json("POST", "/api/workspace", {"workspace": "nope"})[0], 400)
        self.assertEqual(self.read_json("POST", "/api/workspace", {"path": str(workspace)})[0], 400)
        self.assertEqual(self.read_json("GET", "/api/sessions")[1]["sessions"], [])

    def test_static_page_offers_workspace_and_rename_controls(self):
        body = self.request("GET", "/", auth=False).read().decode()
        for marker in ("new-session-workspace", "settings-workspace", "edit-session", "会话设置"):
            self.assertIn(marker, body)
        self.assertIn("edit-session", self.request("GET", "/app.js", auth=False).read().decode())

    def test_every_element_the_browser_script_uses_exists_in_the_page(self):
        static = Path(__file__).resolve().parents[1] / "chat_agent" / "web_static"
        script = (static / "app.js").read_text(encoding="utf-8")
        page = (static / "index.html").read_text(encoding="utf-8")
        for name in sorted(set(re.findall(r"byId\('([^']+)'\)", script))):
            self.assertIn(f'id="{name}"', page, f"app.js reads #{name} but index.html has no such element")

    def test_chat_without_api_key_returns_friendly_error(self):
        session = self.create()
        self.server.api_key = ""
        self.assertFalse(self.read_json("GET", "/api/sessions")[1]["configured"])
        self.assertEqual(self.read_json("POST", f"/api/sessions/{session}/chat", {"text": "你好"})[0], 503)
