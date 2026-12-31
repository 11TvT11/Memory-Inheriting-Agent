"""本机网页界面和可选的局域网配对入口。使用 python -m chat_agent.web 启动。"""

import argparse
import json
import logging
import os
import re
import secrets
import socket
import subprocess
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import stat
from threading import Event, Lock
from time import monotonic, time

from dotenv import load_dotenv

from .experience import Experience
from .cognition import Cognition, Conflict
from .task_board import TaskBoard
from .runtime import Runtime
from .agent import DEFAULT_MODEL, ChatAgent, ChatError, context_usage
from .memory import TURN_FILE, MemoryError, MemoryStore, SessionBusy
from .safe_tools import PROJECT_ROOT
from .session_stats import SessionStats
from .tool_registry import verified_answer
from . import logsetup, tool_activity, lan

log = logging.getLogger("chat_agent.web")

HOST = "127.0.0.1"
PORT = 8765
STATIC = Path(__file__).with_name("web_static")
SESSION_ROUTE = re.compile(r"/api/sessions/([0-9]{1,12})(?:/(chat|branch|delete|settings|stop|board|experience|knowledge|live|events|workflows))?")
APPROVAL_ROUTE = re.compile(r"/api/approvals/([a-f0-9]{32})")
ASSETS = {"/": ("index.html", "text/html"), "/styles.css": ("styles.css", "text/css"),
          "/app.js": ("app.js", "text/javascript"), "/knowledge.js": ("knowledge.js", "text/javascript")}
MAX_MESSAGE = 20_000
MAX_REQUEST = 128 * 1024
MAX_TURNS = 100
MAX_HISTORY_CHARS = 320_000
APPROVAL_SECONDS = 240


class WorkspaceError(MemoryError):
    """请求中的工作区路径无效，应返回请求参数错误。"""


def read_transcript(session):
    """仅读取用户可见的提问和最终回答，包括已归档的轮次。"""
    try:
        paths = [path for _, path in sorted(session._files(session.raw, TURN_FILE), reverse=True)]
        turns, remaining = [], MAX_HISTORY_CHARS
        read_budget = 32 * 1024 * 1024
        for path in paths[:MAX_TURNS]:
            size = path.stat().st_size
            if size > read_budget:
                break
            read_budget -= size
            messages = json.loads(path.read_text(encoding="utf-8"))
            question, answer = messages[0], messages[-1]
            if question["role"] != "user" or answer["role"] != "assistant":
                raise ValueError
            user, assistant = question["content"], answer["content"]
            if not isinstance(user, str) or not isinstance(assistant, str):
                raise ValueError
            # 旧版可能先流式输出主要来源的赛程，再用最终回答替换。
            # 读取时恢复合并后的内容，保留原始历史记录。
            task = answer.get("task")
            if not task:
                assistant = verified_answer(messages) or assistant
            tools = tool_activity.collect(messages)
            remaining -= len(user) + len(assistant) + sum(
                len(item["verb"]) + len(item["target"]) + len(item["detail"]) for item in tools)
            if remaining < 0:
                break
            reply = {"role": "assistant", "content": assistant}
            if task:
                reply["tree"] = task["tree"]
            if tools:
                reply["tools"] = tools
            turns.append([{"role": "user", "content": user}, reply])
        return [entry for turn in reversed(turns) for entry in turn], len(turns) != len(paths)
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        raise MemoryError("无法读取该会话的历史记录。") from None


class BrowserApprovals:
    def __init__(self):
        self.lock = Lock()
        self.pending = {}

    def ask(self, request, emit, cancelled=lambda: False):
        ticket = secrets.token_hex(16)
        signal = Event()
        entry = {"signal": signal, "approved": False, "answered": False, "expires": monotonic() + APPROVAL_SECONDS}
        with self.lock:
            self.pending[ticket] = entry
        started = monotonic()
        log.info("审批请求 [%s] %s → %s，等待用户在网页确认", request.action, request.path, ticket[:8])
        try:
            emit("approval", id=ticket, action=request.action, path=request.path, effect=request.effect)
            while True:
                remaining = entry["expires"] - monotonic()
                if cancelled() or remaining <= 0:
                    emit("approval_expired", id=ticket)
                    log.warning("审批超时 [%s] %s，%.0f 秒内未决定，按拒绝处理",
                                ticket[:8], request.action, monotonic() - started)
                    return False
                if signal.wait(min(remaining, 1)):
                    emit("approval_decided", id=ticket)
                    log.info("审批结果 [%s] %s：%s（等待 %.0f 秒）", ticket[:8], request.action,
                             "已批准" if entry["approved"] else "已拒绝", monotonic() - started)
                    return entry["approved"]
                emit("ping")
        finally:
            with self.lock:
                self.pending.pop(ticket, None)

    def decide(self, ticket, approved):
        with self.lock:
            entry = self.pending.get(ticket)
            if entry is None or entry["answered"] or entry["expires"] <= monotonic():
                log.warning("审批提交 [%s] 被忽略：%s", ticket[:8],
                            "已处理" if entry and entry["answered"] else "已过期或不存在")
                return False
            entry.update(approved=approved, answered=True)
            entry["signal"].set()
            return True


class WebServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 上地址复用会让两个实例同时占用同一端口，审批和写入可能落到不同进程。
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, port, store, api_key, model=DEFAULT_MODEL, agent_factory=ChatAgent):
        super().__init__((HOST, port), Handler)
        self.origin = f"http://{HOST}:{self.server_port}"
        self.host_header = f"{HOST}:{self.server_port}"
        self.token = secrets.token_urlsafe(32)
        self.store = store
        self.api_key = api_key
        self.model = model
        self.agent_factory = agent_factory
        self.approvals = BrowserApprovals()
        self.chat_lock = Lock()
        self.runtime = Runtime(self)
        self.sharing = lan.Sharing()

    def server_close(self):
        if hasattr(self,"sharing"):
            self.sharing.stop()
            self.runtime.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        self.site = self.server
        self.remote = isinstance(self.site,lan.LanServer)
        if self.remote:
            self.server = self.site.owner
        self.request.settimeout(15)
        super().setup()

    def log_message(self, *_):
        pass

    def _headers(self, status, mime, size=None):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        if size is not None:
            self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin" if self.remote else "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()

    def _json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._headers(status, "application/json", len(body))
        self.wfile.write(body)

    def _paired(self):
        try:
            cookies = SimpleCookie(self.headers.get("Cookie",""))
            return self.site.valid(cookies["__Host-vct"].value)
        except (KeyError,CookieError):
            return False

    def _pair(self, mutate):
        if not mutate and self.path=="/styles.css":
            return True
        if mutate and self.path=="/pair" and self.headers.get_all("Origin")==[self.site.origin]:
            lengths = self.headers.get_all("Content-Length") or []
            if (len(lengths)==1 and lengths[0]=="13" and not self.headers.get("Transfer-Encoding")
                    and self.headers.get_content_type()=="application/x-www-form-urlencoded"):
                body = self.rfile.read(13)
                if re.fullmatch(b"code=[0-9]{8}",body):
                    cookie = self.site.login(body[5:].decode("ascii"))
                    if cookie:
                        self.send_response(303)
                        self.send_header("Location","/")
                        self.send_header("Cache-Control","no-store")
                        self.send_header("Set-Cookie",f"__Host-vct={cookie}; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200")
                        self.end_headers()
                        return False
        if self.path in ("/","/pair"):
            page = (STATIC/"pair.html").read_text(encoding="utf8")
            message = "配对码无效或已过期，请在电脑上重新开启共享。" if mutate else ""
            body = page.replace("__MESSAGE__",message).encode()
            self._headers(403 if mutate else 200,"text/html",len(body))
            self.wfile.write(body)
        else:
            self._json(401,{"error":"手机未配对或登录已过期，请重新登录。"})
        return False

    def _authorize(self, *, mutate=False):
        if self.headers.get_all("Host") != [self.site.host_header] or self.headers.get("Sec-Fetch-Site") == "cross-site":
            self._json(403, {"error": "访问地址不匹配。"})
            return False
        if self.remote:
            if not self._paired():
                return self._pair(mutate)
            if self.path=="/api/sharing":
                self._json(403,{"error":"请在电脑端管理配对。"})
                return False
        if not self.path.startswith("/api/"):
            return True
        tokens = self.headers.get_all("X-Agent-Token") or []
        valid_token = len(tokens) == 1 and secrets.compare_digest(tokens[0].encode("utf-8"), self.server.token.encode("ascii"))
        origins = self.headers.get_all("Origin") or []
        if not valid_token or (origins != [self.site.origin] and (mutate or origins)):
            self._json(403, {"error": "页面会话已失效或请求来源不受信任，请刷新本机页面。"})
            return False
        return True

    def _body(self):
        if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/json":
            raise ValueError
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,6}", lengths[0]):
            raise ValueError
        size = int(lengths[0])
        if not 1 <= size <= MAX_REQUEST:
            raise ValueError
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError
        obj = json.loads(body.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError
        return obj

    def _session_info(self, session):
        return self.server.store._session_info(session.path)

    def _session_payload(self, session):
        messages, truncated = read_transcript(session)
        try:
            usage = context_usage(session)
        except (ChatError, MemoryError):
            usage = None
        return {"session": self._session_info(session), "messages": messages,
                "session_totals": SessionStats(session, self.server.model).totals(),
                "history_truncated": truncated, "context": usage}

    def do_GET(self):
        if not self._authorize():
            return
        asset = ASSETS.get(self.path)
        if asset:
            filename, mime = asset
            try:
                body = (STATIC / filename).read_bytes()
            except OSError:
                self._json(500, {"error": "本地界面资源缺失，请检查项目文件。"})
                return
            if self.path == "/":
                body = body.replace(b"__AGENT_TOKEN__", self.server.token.encode("ascii"))
            self._headers(200, mime, len(body))
            self.wfile.write(body)
            return
        if self.path == "/favicon.ico":
            self._headers(204, "text/plain", 0)
            return
        try:
            if self.path=="/api/live":
                self._json(200,self.server.runtime.view())
                return
            if self.path=="/api/sharing":
                self._json(200,self.server.sharing.info())
                return
            if self.path == "/api/sessions":
                self._json(200, {"sessions": self.server.store.list_sessions(), "model": self.server.model,
                                 "configured": bool(self.server.api_key),
                                 "default_workspace": str(PROJECT_ROOT)})
                return
            match = SESSION_ROUTE.fullmatch(self.path)
            if match and match[2]=="live":
                self._json(200,self.server.runtime.view(match[1]))
                return
            if match and match[2] in ("board","experience","events","workflows","knowledge"):
                session = self.server.store.open_session(match[1])
                workspace = session.info()["workspace"]
                if match[2]=="knowledge":
                    payload = Cognition(TaskBoard(session,workspace,self.server.api_key)).view()
                elif match[2]=="events":
                    payload = dict(events=TaskBoard(session,workspace).db.events())
                elif match[2]=="workflows":
                    payload = dict(items=Experience(session,workspace).workflows())
                elif match[2]=="board":
                    board = TaskBoard(session,workspace,self.server.api_key)
                    if not self.server.runtime.active(session.id):
                        try:
                            with session.turn_lock():
                                board.reconcile()
                                board.import_pending()
                        except SessionBusy:
                            pass
                    payload = board.read()
                    active = self.server.runtime.active(match[1])
                    if not active or active[0]!=session.id:
                        for task in payload["tasks"]:
                            if task["status"]=="running":
                                task["status"]="paused"
                else:
                    payload = {"items":Experience(session,workspace).list()}
                self._json(200,payload)
                return
            if match and not match[2]:
                session = self.server.store.open_session(match[1])
                self._json(200, self._session_payload(session))
                return
        except MemoryError as exc:
            self._json(404 if str(exc).startswith("没有找到会话") else 500, {"error": str(exc)})
            return
        self._json(404, {"error": "未找到此页面或接口。"})

    def do_POST(self):
        if not self._authorize(mutate=True):
            return
        try:
            data = self._body()
        except (ValueError, OSError, RecursionError):
            self._json(400, {"error": "请求格式无效或超过大小限制。"})
            return
        # 手机上传期间可能已关闭共享或登录到期，执行操作前再次确认。
        if self.remote and not self._paired():
            self._json(401, {"error": "配对已失效，本次操作未执行。"})
            return
        try:
            if self.path=="/api/sharing":
                try:
                    if data=={"action":"stop"}:
                        self.server.sharing.stop()
                    elif data.get("action")=="start":
                        self.server.sharing.start(self.server,data.get("address"),Handler)
                    else:
                        raise ValueError()
                except ValueError:
                    self._json(400,{"error":"请先关闭已有共享，再选择当前电脑的局域网地址。"})
                    return
                except (OSError,subprocess.SubprocessError):
                    self._json(503,{"error":"无法启动 HTTPS，请检查 OpenSSL、网卡地址和端口占用。"})
                    return
                self._json(200,self.server.sharing.info())
                return
            if self.path == "/api/sessions":
                if not self.server.chat_lock.acquire(blocking=False):
                    self._json(409, {"error": "另一个回复仍在生成，请稍候。"})
                    return
                try:
                    title = data.get("title", "")
                    workspace = data.get("workspace")
                    if not isinstance(title, str) or len(title) > 120 or not isinstance(workspace, (str, type(None))):
                        self._json(400, {"error": "会话名称或工作区格式无效。"})
                        return
                    if isinstance(workspace, str) and not workspace.strip():
                        workspace = None
                    if workspace is not None:
                        workspace = self._validate_workspace(workspace)
                    session = self.server.store.create_session(title=title.strip(), workspace=workspace)
                finally:
                    self.server.chat_lock.release()
                self._json(201, self._session_payload(session))
                return
            match = APPROVAL_ROUTE.fullmatch(self.path)
            if match and data.keys() == {"approved"} and type(data["approved"]) is bool:
                if self.server.approvals.decide(match[1], data["approved"]):
                    self._json(200, {"ok": True})
                else:
                    self._json(409, {"error": "此次审批已过期或已经处理。"})
                return
            match = SESSION_ROUTE.fullmatch(self.path)
            if match and match[2]=="knowledge":
                session = self.server.store.open_session(match[1])
                graph = Cognition(TaskBoard(session,session.info()["workspace"],self.server.api_key))
                task = data.get("task")
                if task is not None and (not isinstance(task,str) or not re.fullmatch("[a-f0-9]{32}",task)):
                    self._json(400,{"error":"无效任务"})
                    return
                try:
                    if data.get("action")!="view":
                        graph.edit(data)
                    self._json(200, graph.view(task))
                except Conflict as exc:
                    self._json(409,{"error":str(exc)})
                except ValueError as exc:
                    self._json(400,{"error":str(exc)})
                return
            if match and match[2] in ("board","experience","workflows"):
                session = self.server.store.open_session(match[1])
                workspace = session.info()["workspace"]
                if match[2]=="workflows":
                    library = Experience(session,workspace,self.server.api_key)
                    library.vote(data.get("id"),data.get("approved"))
                    self._json(200,{"items":library.workflows()})
                    return
                if match[2]=="experience":
                    library = Experience(session,workspace,self.server.api_key)
                    library.edit(data)
                    self._json(200,{"items":library.list()})
                    return
                board = TaskBoard(session,workspace,self.server.api_key)
                active = self.server.runtime.active(match[1])
                if data.get("run") and (not active or active[:2]!=(session.id,data["run"])):
                    self._json(409,{"error":"本次运行已结束，请重新选择任务。"})
                    return
                payload = board.update(data)
                if (payload["updates"][-1]["kind"]=="adjust" and active and active[0]==session.id
                        and payload["tasks"][-1]["id"]==data["task"]):
                    active[2].set()
                self._json(200,payload)
                return
            if match and match[2] == "settings":
                self._update_settings(match[1], data)
                return
            if self.path == "/api/workspace":
                if data.keys() != {"workspace"}:
                    self._json(400, {"error": "工作区参数无效。"})
                    return
                self._json(200, {"workspace": self._validate_workspace(data["workspace"])})
                return
            if match and match[2] in {"branch", "delete"}:
                self._mutate_session(match[1], match[2], data)
                return
            if match and match[2] == "stop":
                active = self.server.runtime.active(match[1])
                if active and active[:2] == (match[1], data.get("run")):
                    active[2].set()
                    self._json(200, {"ok": True})
                else:
                    self._json(409, {"error": "本次任务已结束。"})
                return
            if match and match[2] == "chat":
                text = data.get("text")
                if (set(data)-{"text","limits","background"} or type(data.get("background",False)) is not bool or not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_MESSAGE
                        or re.search(r"[\ud800-\udfff]", text)):
                    self._json(400, {"error": f"请输入 1 到 {MAX_MESSAGE} 字的消息。"})
                    return
                if not self.server.api_key:
                    self._json(503, {"error": "尚未配置 DeepSeek API 密钥，请设置后重启网页服务。"})
                    return
                limits = data.get("limits",{})
                bounds = {"tokens":10000000,"requests":1000,"seconds":86400,"parallel":3}
                if not isinstance(limits,dict) or any(k not in bounds or type(v)!=int or not 1<=v<=bounds[k]
                                                     for k,v in limits.items()):
                    self._json(400,{"error":"请检查任务预算。"})
                    return
                self._chat(match[1], text.strip(),limits,data.get("background",False))
                return
        except SessionBusy as exc:
            self._json(409, {"error": str(exc)})
            return
        except WorkspaceError as exc:
            self._json(400, {"error": str(exc)})
            return
        except MemoryError as exc:
            self._json(404 if str(exc).startswith("没有找到会话") else 500, {"error": str(exc)})
            return
        self._json(404, {"error": "未找到接口，或参数不符合请求格式。"})

    @staticmethod
    def _validate_workspace(value):
        if not isinstance(value, str) or not value or len(value) > 2048:
            raise WorkspaceError("工作区必须是有效的绝对路径。")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise WorkspaceError("工作区必须是绝对路径。")
        try:
            path = path.resolve(strict=True)
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise WorkspaceError("工作区必须是普通目录，不能是链接目录。")
        except OSError:
            raise WorkspaceError("工作区不存在或无法访问。") from None
        return str(path)

    def _update_settings(self, session_id, data):
        if set(data) - {"title", "workspace"} or not data:
            self._json(400, {"error": "会话设置参数无效。"})
            return
        title = data.get("title")
        workspace = data.get("workspace")
        if title is not None and (not isinstance(title, str) or len(title) > 120):
            self._json(400, {"error": "会话名称无效。"})
            return
        if isinstance(workspace, str) and not workspace.strip():
            workspace = None
        if workspace is not None:
            workspace = self._validate_workspace(workspace)
        session = self.server.store.update_session(session_id,
                                                    title=title.strip() if title is not None else None,
                                                    workspace=workspace)
        self._json(200, {"session": self._session_info(session)})

    def _mutate_session(self, session_id, action, data):
        if (action == "branch" and data) or (action == "delete" and (data.keys() != {"confirm"} or data["confirm"] is not True)):
            self._json(400, {"error": "会话操作参数有误；删除需要明确确认。"})
            return
        if not self.server.chat_lock.acquire(blocking=False):
            self._json(409, {"error": "另一个回复仍在生成，请稍候。"})
            return
        try:
            if self.server.runtime.active(session_id):
                raise SessionBusy("请等当前会话完成后再操作。")
            if action == "branch":
                branch = self.server.store.branch_session(session_id)
                status, payload = 201, self._session_payload(branch)
            else:
                self.server.store.delete_session(session_id)
                status, payload = 200, {"ok": True}
        finally:
            self.server.chat_lock.release()
        self._json(status, payload)

    def _chat(self, session_id, text, limits, background):
        with self.server.chat_lock:
            job = self.server.runtime.submit(session_id,text,limits)
        if background:
            job.detached.set()
            self._json(202,dict(run=job.key))
            return
        try:
            self._headers(200,"application/x-ndjson")
            for event in job.stream():
                if self.remote and not self._paired():
                    return
                self.wfile.write((json.dumps(event,ensure_ascii=False)+"\n").encode("utf8"))
                self.wfile.flush()
        except OSError:
            log.info("会话 %s 的订阅已断开，任务仍由后台执行。",session_id)
        finally:
            job.detached.set()


def main():
    parser = argparse.ArgumentParser(description="启动本地 Agent，可从网页开启手机配对。")
    parser.add_argument("--port", type=int, default=PORT, help=f"本地端口（默认 {PORT}）")
    parser.add_argument("--verbose", action="store_true", help="把流式事件和工具细节也打印到控制台")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口须为 1 到 65535。")
    path = logsetup.setup(verbose=args.verbose)
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", interpolate=False)
    key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    model = os.getenv("DEEPSEEK_MODEL", "").strip() or DEFAULT_MODEL
    try:
        server = WebServer(args.port, MemoryStore(), key, model)
    except OSError as exc:
        log.error("无法启动本地服务（端口 %s）：%s", args.port, exc)
        parser.exit(1, f"无法启动本地服务（端口 {args.port}）：{exc}\n")
    with server:
        print(f"十一agent 聊天界面：{server.origin}/（Ctrl+C 停止）", flush=True)
        print(f"运行日志：{path}" if path else "运行日志：仅控制台（日志文件不可写）", flush=True)
        log.info("服务已启动 %s，模型 %s，密钥%s", server.origin, model, "已配置" if key else "未配置")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            log.info("收到 Ctrl+C，服务停止")


if __name__ == "__main__":
    main()
