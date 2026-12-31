"""管理带编号的本地会话、滚动更新的情景摘要和 Markdown 索引。"""

import errno
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4
from typing import List, Tuple, Optional

MEMORY_DIR = Path(__file__).resolve().parents[1] / "memory"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
# 轮次上限设得较高，通常由下方的 1M 输入预算触发压缩。
RECENT_TURNS = 10_000
# 以 token 为单位设置模型输入预算。请求预计超出预算时触发压缩，
# 本地记忆文件始终保留完整内容。
INPUT_BUDGET = 1_000_000
# 分小批生成摘要，控制每次摘要请求的输入量。
SUMMARY_BATCH_BUDGET = 18_000
# 磁盘中滚动情景摘要的大小上限。
EPISODE_LIMIT_TOKENS = 200_000
SESSION_ID = re.compile(r"[0-9]{1,12}")
MAX_SESSION_ID = 999_999_999_999
MAX_BRANCH_ENTRIES = 20_000
MAX_BRANCH_BYTES = 128 * 1024 * 1024
TURN_FILE = re.compile(r"([0-9]{8,})\.json")
EPISODE_FILE = re.compile(r"([0-9]{8,})-([0-9]{8,})\.md")
TOKEN_PART = re.compile(r"[A-Za-z0-9_]+|[^\s\x00-\x7f]|[^\w\s]|\s+")
DEFAULT_GOAL = "# 未设置目标\n"
GOAL_STATUSES = {"active": "进行中", "done": "已完成", "paused": "已暂停"}
GOAL_FIELDS = {"constraints": "约束", "decisions": "已确认决定", "progress": "进展", "next_steps": "待办"}
SECRET = re.compile(r"\b(?:sk-[\w-]{12,}|Bearer\s+[\w.-]{12,})|-----BEGIN [^-]*PRIVATE KEY-----", re.IGNORECASE)


class MemoryError(Exception):
    """本地会话或记忆操作未能完成。"""


class SessionBusy(MemoryError):
    """另一写入方尝试修改正在处理的会话。"""


def estimate_tokens(text):
    """按保守规则估算中文、ASCII 文本和 JSON 的 token 数量，不进行精确分词。"""
    return sum((len(part) + 2) // 3 if part.isascii() else 1 for part in TOKEN_PART.findall(text))


def history_view(content, ref):
    """仅精简已归档且可回查的结果，旧会话读取时也可使用，不修改原始文件。"""
    if not isinstance(ref, str) or not re.fullmatch(r"r[0-9]{1,12}_[0-9a-f]{32}", ref):
        return content
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        return content
    if not isinstance(data, dict) or data.get("result_id") != ref or data.get("history_only"):
        return content
    if data.get("mode") != "direct" and estimate_tokens(content) <= 600:
        return content
    # 只保留有界的定位信息和结论。工具调用及最终回答仍由原来的对话协议承载。
    short = {"result_id": ref, "history_only": True, "mode": data.get("mode")}
    metadata = data.get("metadata") if data.get("mode") != "direct" else data
    if isinstance(metadata, dict):
        for key in ("status", "ok", "returncode", "job_id", "path", "csv_path", "source_url",
                    "requested_url", "title", "row_count", "preview_truncated", "truncated", "partial"):
            if key in metadata and len(str(metadata[key])) <= 200:
                short[key] = metadata[key]
    if isinstance(data.get("analysis"), dict):
        analysis = data["analysis"]
        short["summary"] = str(analysis.get("summary", ""))[:200]
        short["complete"] = analysis.get("complete") is True
    if data.get("error"):
        short["error"] = str(data["error"])[:160]
    if isinstance(data.get("columns"), list) and isinstance(data.get("rows"), list):
        short["table"] = True
        if len(str(data["columns"])) <= 240:
            short["columns"] = data["columns"]
        # 保留已计算的排名证据，避免追问冠亚军时逐页重读整张表。
        stats = data.get("full_table_stats")
        if isinstance(stats, list):
            ranks = [{k: item[k] for k in ("column","where","top_two","top_gap") if k in item}
                     for item in stats[:2] if isinstance(item, dict)]
            while ranks and estimate_tokens(json.dumps(ranks, ensure_ascii=False)) > 600:
                ranks.pop(0)
            if ranks:
                short["ranking"] = ranks
    short["recall"] = "细节按编号回查"
    result = json.dumps(short, ensure_ascii=False)
    return result if estimate_tokens(result) < estimate_tokens(content) else content


def _atomic_write(path, text, *, replace=True):
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as file:
            tmp = Path(file.name)
            file.write(text)
        if replace:
            os.replace(tmp, path)
        elif os.name == "nt":
            # 在 Windows 上，目标已存在时重命名会失败。
            os.rename(tmp, path)
        else:
            # 以原子方式保存不可变的对话轮次，避免覆盖其他进程并发写入的内容。
            os.link(tmp, path)
    finally:
        if tmp is not None and tmp.exists():
            tmp.unlink()


def _goal_info(text):
    lines = text.splitlines()
    title = lines[0].lstrip("# ") if lines else "未设置目标"
    status = next((line[3:].strip() for line in lines[1:4] if line.startswith("状态：")), "未设置")
    return title, status


def format_goal(args, api_key=""):
    """写入磁盘前，校验工具提供的完整替换快照。"""
    if not isinstance(args, dict) or not args.keys() <= {"goal", "status", *GOAL_FIELDS}:
        raise MemoryError("目标记忆参数无效。")
    goal = args.get("goal")
    status = args.get("status", "active")
    if not isinstance(goal, str) or not goal.strip() or len(goal.strip()) > 96 or len(goal.splitlines()) != 1:
        raise MemoryError("请提供一行不超过 96 字符的明确目标。")
    if not isinstance(status, str) or status not in GOAL_STATUSES:
        raise MemoryError("目标状态须为 active、done 或 paused。")
    lines = [f"# {goal.strip()}", "", f"状态：{GOAL_STATUSES[status]}"]
    for field, heading in GOAL_FIELDS.items():
        items = args.get(field, [])
        if not isinstance(items, list) or len(items) > 5 or any(
            not isinstance(item, str) or not item.strip() or len(item) > 180 or len(item.splitlines()) != 1 for item in items
        ):
            raise MemoryError(f"{heading}须为不超过 5 条的简短单行文本。")
        if items:
            lines += ["", f"## {heading}", *("- " + item.strip() for item in items)]
    markdown = "\n".join(lines) + "\n"
    if SECRET.search(markdown) or (api_key and api_key in markdown):
        raise MemoryError("目标记忆中检测到疑似密钥，未保存。")
    if estimate_tokens(markdown) > 750:
        raise MemoryError("目标记忆过长，请保留必要的目标、约束和进展。")
    return markdown


@dataclass
class Snapshot:
    goal: str
    summary: str
    compacted_through: int
    turns: List[Tuple[int, list]]
    task_state: Optional[dict] = None
    # 只供宿主判断连续重试，不把执行记录带入模型上下文。
    retry_workspace: str = ""
    retry_path: str = ""
    table_receipt: Optional[dict] = None

    @property
    def last_turn(self):
        return self.turns[-1][0] if self.turns else self.compacted_through


def _local_entry(path, mode, *, optional=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    if not mode(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise MemoryError("会话路径不是普通本地文件或目录，已停止操作。")
    return info


def _clean_title(title):
    """会话名称会写入 INDEX.md 并在界面中显示，因此限制为单行并控制长度。"""
    if not isinstance(title, str):
        raise MemoryError("会话名称必须是文本。")
    title = title.strip()
    if len(title) > 120 or any(ord(char) < 32 for char in title):
        raise MemoryError("会话名称须为不超过 120 字符的单行文本。")
    return title


def _normalize_workspace(value):
    """工作区根目录使用绝对路径，由调用方确认目录是否存在。"""
    if value is None:
        return str(PROJECT_ROOT)
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise MemoryError("工作区必须是有效的绝对路径。")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise MemoryError("工作区必须是绝对路径。")
    return str(path.resolve())


class MemoryStore:
    def __init__(self, root=MEMORY_DIR):
        self.root = Path(root)
        self.sessions = self.root / "sessions"
        self.trash = self.root / "trash"

    @contextmanager
    def _mutation(self, *, turn_id=None):
        self.root.mkdir(parents=True, exist_ok=True)
        _local_entry(self.root, stat.S_ISDIR)
        lock = self.root / (f".turn-{turn_id}.lock" if turn_id else ".session-lock")
        _local_entry(lock, stat.S_ISREG, optional=True)
        # 进程退出后操作系统会释放锁，切勿删除锁文件。
        with lock.open("a+b") as stream:
            if os.name == "nt":
                import msvcrt
                if not os.fstat(stream.fileno()).st_size:
                    stream.write(b"\0")
                    stream.flush()
                def acquire():
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                def release():
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                def acquire():
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                def release():
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            deadline = monotonic() + 6
            while True:
                try:
                    acquire()
                    break
                except OSError as exc:
                    if turn_id:
                        raise SessionBusy("该会话正在处理另一轮请求，或无法取得会话锁。") from None
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK} or monotonic() >= deadline:
                        raise MemoryError("无法取得本地会话写入锁，请稍后重试。") from None
                    sleep(.04)
            try:
                yield
            finally:
                release()

    def list_sessions(self):
        try:
            return [self._session_info(path) for path in self._session_paths()]
        except (OSError, UnicodeError) as exc:
            raise MemoryError(f"无法读取本地会话列表：{exc.strerror if isinstance(exc, OSError) else '文件编码无效'}") from None

    def _session_paths(self):
        if not _local_entry(self.root, stat.S_ISDIR, optional=True) or not _local_entry(self.sessions, stat.S_ISDIR, optional=True):
            return []
        return sorted((p for p in self.sessions.iterdir() if SESSION_ID.fullmatch(p.name)
                       and _local_entry(p, stat.S_ISDIR, optional=True)), key=lambda p: int(p.name))

    @staticmethod
    def _session_info(path):
        goal = path / "goal.md"
        goal_info = _local_entry(goal, stat.S_ISREG, optional=True)
        title, status = _goal_info(goal.read_text(encoding="utf-8") if goal_info else DEFAULT_GOAL)
        stamps = [_local_entry(path, stat.S_ISDIR).st_mtime]
        for directory in (path / "raw", path / "episodes"):
            info = _local_entry(directory, stat.S_ISDIR, optional=True)
            if info:
                stamps.append(info.st_mtime)
        if goal_info:
            stamps.append(goal_info.st_mtime)
        parent_id = None
        title = title if title != "未设置目标" else ""
        workspace = str(PROJECT_ROOT)
        meta = path / "meta.json"
        meta_info = _local_entry(meta, stat.S_ISREG, optional=True)
        if meta_info:
            try:
                if meta_info.st_size > 1024:
                    raise ValueError
                metadata = json.loads(meta.read_text(encoding="utf-8"))
                parent_id = metadata.get("parent_id")
                if parent_id is not None and (not isinstance(parent_id, str) or not SESSION_ID.fullmatch(parent_id)):
                    raise ValueError
                if isinstance(metadata.get("title"), str):
                    title = metadata["title"][:120]
                if isinstance(metadata.get("workspace"), str) and metadata["workspace"]:
                    workspace = metadata["workspace"]
            except (ValueError, KeyError, TypeError):
                raise MemoryError("会话分支信息无效。") from None
        updated_at = datetime.fromtimestamp(max(stamps), tz=timezone.utc).isoformat(timespec="seconds")
        return {"id": path.name, "title": title, "status": status, "updated_at": updated_at,
                "parent_id": parent_id, "workspace": workspace}

    def _high_water(self):
        counter = self.root / ".last-session-id"
        info = _local_entry(counter, stat.S_ISREG, optional=True)
        last = max((int(path.name) for path in self._session_paths()), default=0)
        if info:
            value = counter.read_text(encoding="ascii").strip() if info.st_size < 32 else ""
            if not SESSION_ID.fullmatch(value):
                raise MemoryError("本地会话编号记录无效。")
            last = max(last, int(value))
        return last

    def _next_id(self):
        last = self._high_water()
        if last >= MAX_SESSION_ID:
            raise MemoryError("已达到本地会话编号上限。")
        number = f"{last + 1:02d}"
        _atomic_write(self.root / ".last-session-id", number + "\n")
        return number

    def _publish(self, populate):
        self.sessions.mkdir(exist_ok=True)
        _local_entry(self.sessions, stat.S_ISDIR)
        with TemporaryDirectory(dir=self.sessions, prefix=".session-stage-") as work:
            staged = Path(work) / "session"
            staged.mkdir()
            populate(staged)
            number = self._next_id()
            destination = self.sessions / number
            staged.rename(destination)
            try:
                self._write_index()
            except (OSError, UnicodeError, MemoryError):
                destination.rename(staged)
                raise
        return MemorySession(self, number)

    def create_session(self, title="", workspace=None):
        title, workspace = _clean_title(title), _normalize_workspace(workspace)
        try:
            with self._mutation():
                def populate(staged):
                    _atomic_write(staged / "goal.md", DEFAULT_GOAL)
                    metadata = {"title": title, "workspace": workspace}
                    _atomic_write(staged / "meta.json", json.dumps(metadata, ensure_ascii=False) + "\n")
                return self._publish(populate)
        except (OSError, UnicodeError):
            raise MemoryError("无法创建本地会话，请检查 memory 目录权限。") from None

    def branch_session(self, source_id):
        try:
            with self._mutation():
                source = self.open_session(source_id)
                source_info = self._session_info(source.path)
                def populate(staged):
                    paths = []
                    if _local_entry(source.goal_file, stat.S_ISREG, optional=True):
                        paths.append(source.goal_file)
                    for directory, pattern in ((source.raw, TURN_FILE), (source.episodes, EPISODE_FILE)):
                        for _, path in source._files(directory, pattern):
                            paths.append(path)
                            if len(paths) > MAX_BRANCH_ENTRIES:
                                raise MemoryError("会话历史文件太多，未创建分支。")
                    remaining = MAX_BRANCH_BYTES
                    for path in paths:
                        target = staged / path.relative_to(source.path)
                        target.parent.mkdir(exist_ok=True)
                        info = _local_entry(path, stat.S_ISREG)
                        if info.st_size > remaining:
                            raise MemoryError("会话原文超过分支复制上限，未创建分支。")
                        with path.open("rb") as src, target.open("xb") as dst:
                            for data in iter(lambda: src.read(65536), b""):
                                remaining -= len(data)
                                if remaining < 0:
                                    raise MemoryError("会话原文超过分支复制上限，未创建分支。")
                                dst.write(data)
                    if not (staged / "goal.md").is_file():
                        _atomic_write(staged / "goal.md", DEFAULT_GOAL)
                    _atomic_write(staged / "meta.json", json.dumps(
                        {"parent_id": source.id, "title": source_info["title"], "workspace": source_info["workspace"]},
                        ensure_ascii=False) + "\n")
                return self._publish(populate)
        except (OSError, UnicodeError):
            raise MemoryError("无法复制当前会话，原会话不受影响。") from None

    def delete_session(self, session_id):
        try:
            with self.open_session(session_id).turn_lock(), self._mutation():
                source = self.open_session(session_id)
                # 保留已分配的最大会话编号，兼容旧版本创建的会话。
                last = self._high_water()
                _atomic_write(self.root / ".last-session-id", f"{last:02d}\n")
                self.trash.mkdir(exist_ok=True)
                _local_entry(self.trash, stat.S_ISDIR)
                target = self.trash / f"{source.id}-{uuid4().hex}"
                source.path.rename(target)
                try:
                    self._write_index()
                except (OSError, UnicodeError, MemoryError):
                    target.rename(source.path)
                    raise
        except (OSError, UnicodeError):
            raise MemoryError("无法移除会话，请检查本地记忆目录权限。") from None

    def open_session(self, session_id):
        if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
            raise MemoryError("会话编号无效，请输入如「会话:01」。")
        session_id = f"{int(session_id):02d}"
        try:
            if (_local_entry(self.root, stat.S_ISDIR, optional=True)
                    and _local_entry(self.sessions, stat.S_ISDIR, optional=True)
                    and _local_entry(self.sessions / session_id, stat.S_ISDIR, optional=True)):
                return MemorySession(self, session_id)
        except OSError:
            raise MemoryError("无法打开本地会话，请检查 memory 目录权限。") from None
        raise MemoryError(f"没有找到会话 {session_id}。")

    def update_session(self, session_id, *, title=None, workspace=None):
        title = _clean_title(title) if title is not None else None
        workspace = _normalize_workspace(workspace) if workspace is not None else None
        with self.open_session(session_id).turn_lock(), self._mutation():
            session = self.open_session(session_id)
            info = self._session_info(session.path)
            metadata = {"title": info.get("title", ""), "workspace": info.get("workspace", str(PROJECT_ROOT))}
            if title is not None:
                metadata["title"] = title
            if workspace is not None:
                metadata["workspace"] = workspace
            _atomic_write(session.path / "meta.json", json.dumps(metadata, ensure_ascii=False) + "\n")
            self._write_index()
            return session

    def _write_index(self):
        lines = ["# 总记忆索引", "", "本索引列出本地记忆文件，不发送给模型。时间为 UTC。", ""]
        for path in self._session_paths():
            info = self._session_info(path)
            prefix = f"sessions/{info['id']}"
            lines += [f"## 会话 {info['id']}：{info['title']}", "", f"状态：{info['status']} · 更新于 {info['updated_at']}", "", f"- [目标记忆]({prefix}/goal.md)"]
            for folder, pattern, label in (("episodes", EPISODE_FILE, "情景摘要"), ("raw", TURN_FILE, "本地原文")):
                directory = path / folder
                if directory.is_dir():
                    for _, file in sorted(MemorySession._files(directory, pattern)):
                        lines.append(f"- [{label} {file.stem}]({prefix}/{folder}/{file.name})")
            lines.append("")
        _atomic_write(self.root / "INDEX.md", "\n".join(lines) + "\n")


class MemorySession:
    def __init__(self, store, session_id):
        self.store = store
        self.id = session_id
        self.path = store.sessions / session_id
        self.raw = self.path / "raw"
        self.episodes = self.path / "episodes"
        self.goal_file = self.path / "goal.md"

    @contextmanager
    def turn_lock(self):
        """让命令行和网页端对同一会话的操作串行执行，期间无需一直持有全局写锁。"""
        self.store.open_session(self.id)
        with self.store._mutation(turn_id=self.id):
            yield

    def info(self):
        """获取当前会话的元数据，包括标题、工作区和分支来源。"""
        self.store.open_session(self.id)
        return self.store._session_info(self.path)

    @staticmethod
    def _files(directory, pattern):
        if _local_entry(directory, stat.S_ISDIR, optional=True):
            return [(tuple(map(int, match.groups())), path) for path in directory.iterdir()
                    if (match := pattern.fullmatch(path.name)) and _local_entry(path, stat.S_ISREG)]
        return []

    def snapshot(self):
        try:
            self.store.open_session(self.id)
            episode = max(self._files(self.episodes, EPISODE_FILE), key=lambda entry: entry[0][1], default=None)
            end = episode[0][1] if episode else 0
            summary = episode[1].read_text(encoding="utf-8") if episode else ""
            goal = (self.goal_file.read_text(encoding="utf-8")
                    if _local_entry(self.goal_file, stat.S_ISREG, optional=True) else DEFAULT_GOAL)
            turns = []
            last_task = None
            retry_workspace = ""
            retry_path = ""
            table_receipt = None
            for (number,), path in sorted(self._files(self.raw, TURN_FILE)):
                if number > end:
                    messages = json.loads(path.read_text(encoding="utf-8"))
                    if number != end + len(turns) + 1 or not isinstance(messages, list) or not messages or not all(
                        isinstance(message, dict) for message in messages
                    ) or messages[0].get("role") != "user" or messages[-1].get("role") != "assistant":
                        raise ValueError("invalid turn archive")
                    if not turns or turns[-1][1][0].get("content") != messages[0].get("content"):
                        retry_workspace = ""
                    # 新版执行轨迹与最终答复一起原子落盘，不进入主会话或滚动摘要。
                    if "task" in messages[-1]:
                        task = messages[-1]["task"]
                        workspace = messages[-1].get("workspace","")
                        events = [e for batch, _ in task.get("observations",[]) for e in batch]
                        # 只读探查后暂停仍应保留原目标，写入或拒绝则重新判断。
                        probes = {"list_local_skills","read_local_skill","load_tool_group","run_cli","read_file"}
                        changed = any(e.get("status")=="skipped" or e.get("name") not in probes
                                      or e.get("action") in ("make_directory","create_empty_file") for e in events)
                        if workspace != retry_workspace or changed or (events and task.get("status")!="partial"):
                            retry_workspace = ""
                        # 只延续同一工作区的失败写入，不能重放已批准操作或绕过拒绝。
                        if (task.get("status")=="partial" and not any(e.get("status")=="skipped" for e in events)
                                and any(e.get("status")=="error" and (e.get("name") in ("write_code","edit_code")
                                            or e.get("action") in ("make_directory","create_empty_file"))
                                        for e in events)):
                            retry_workspace = workspace
                            retry_path = ""
                            # 仅保留受限的相对路径提示，绝不复用旧代码和授权。
                            for msg in reversed(messages):
                                for call in msg.get("tool_calls") or []:
                                    fn = call.get("function",{})
                                    if fn.get("name") not in ("write_code","edit_code"):
                                        continue
                                    try:
                                        target = json.loads(fn["arguments"])["path"]
                                    except (ValueError,TypeError,KeyError):
                                        continue
                                    if (isinstance(target,str) and re.fullmatch(r"[\w./ -]{1,180}",target)
                                            and not Path(target).anchor and ".." not in Path(target).parts):
                                        retry_path = target
                                        break
                                if retry_path:
                                    break
                        if task.get("contracts"):
                            last_task = {"id":task["id"],"status":task["status"],
                                         "objective":task["contracts"][-1]["objective"][:240]}
                        visible = messages[-1].get("decision_text",messages[-1]["content"])
                        # 原始回答供网页溯源，不将伪完成标记送给后续模型。
                        if not task.get("contracts") and visible.lstrip().startswith("[[complete]]"):
                            visible = "该轮没有执行凭证，不能据此认定已核查。"
                        for report in task.get("reports", []):
                            for item in report.get("artifacts", []):
                                if item.get("verified") and item.get("section")=="players" and item.get("root")=="workspace":
                                    table_receipt = dict(workspace=workspace,turn=number,path=item["path"].replace("\\","/"))
                        # 供后续快速定位，内容与旧结果仍要重新校验。
                        if task.get("execution_facts") and last_task:
                            last_task["evidence_turn"] = number
                        messages = [messages[0], {"role":"assistant","content":visible}]
                    # 原始轮次供界面和回查使用，模型及摘要器只接收精简内容和标准协议字段。
                    for i, item in enumerate(messages):
                        if item.get("role") == "tool" and "model_content" in item:
                            if not isinstance(item["model_content"], str):
                                raise ValueError
                            messages[i] = {"role": "tool", "tool_call_id": item["tool_call_id"],
                                           "content": history_view(item["model_content"], item.get("result_id"))}
                    turns.append((number, messages))
            return Snapshot(goal if goal.strip() != DEFAULT_GOAL.strip() else "", summary, end, turns,last_task,retry_workspace,retry_path if retry_workspace else "",table_receipt)
        except (OSError, ValueError, UnicodeError):
            raise MemoryError("无法读取本地记忆：请检查会话文件是否完整。") from None

    def save_turn(self, expected_last, messages, goal=None):
        """先保存已完成的对话轮次，再应用可选的目标快照。"""
        try:
            with self.store._mutation():
                return self._save_turn_locked(expected_last, messages, goal)
        except OSError:
            raise MemoryError("无法保存本轮对话，请检查 memory 目录权限。") from None

    def _save_turn_locked(self, expected_last, messages, goal):
        try:
            if self.snapshot().last_turn != expected_last:
                raise MemoryError("会话已在其他终端更新，请重试。")
            self.raw.mkdir(exist_ok=True)
            _atomic_write(self.raw / f"{expected_last + 1:08}.json", json.dumps(messages, ensure_ascii=False, indent=2) + "\n", replace=False)
        except FileExistsError:
            raise MemoryError("会话已在其他终端更新，请重试。") from None
        except (OSError, UnicodeError):
            raise MemoryError("无法保存本轮对话，请检查 memory 目录权限。") from None

        changed = False
        warnings = []
        try:
            if goal is not None and (not self.goal_file.is_file() or self.goal_file.read_text(encoding="utf-8") != goal):
                _atomic_write(self.goal_file, goal)
                changed = True
        except (OSError, UnicodeError):
            warnings.append("已保存本轮对话，但目标记忆写入失败。")
        try:
            self.store._write_index()
        except (OSError, UnicodeError):
            warnings.append("已保存本轮对话，但总记忆索引未能刷新。")
        return changed, warnings

    def compact(self, snapshot, count, summarize, progress=None, batch_budget=SUMMARY_BATCH_BUDGET):
        """按完整对话轮次分批生成摘要，每批成功后原子提交。"""
        pending = snapshot.turns[:count]
        summary = snapshot.summary
        processed = 0
        while pending:
            if progress:
                progress(processed, count)
            batch, cost = [], 0
            for number, messages in pending:
                size = estimate_tokens(json.dumps(messages, ensure_ascii=False))
                if batch and cost + size > batch_budget:
                    break
                batch.append((number, messages))
                cost += size
            start, end = batch[0][0], batch[-1][0]
            summary = summarize(summary, batch)
            if not isinstance(summary, str) or not summary.strip() or estimate_tokens(summary) > EPISODE_LIMIT_TOKENS:
                raise MemoryError("情景摘要无效或过长，未替换对话原文。")
            try:
                with self.store._mutation():
                    # 这里只核对摘要边界，避免每提交一批就重读所有未压缩的对话。
                    self.store.open_session(self.id)
                    latest = max((bounds[1] for bounds, _ in self._files(self.episodes, EPISODE_FILE)), default=0)
                    if latest != start - 1:
                        raise MemoryError("会话情景记忆已在其他窗口更新，请重试；原文仍留在本地。")
                    self.episodes.mkdir(exist_ok=True)
                    _atomic_write(self.episodes / f"{start:08}-{end:08}.md", summary.strip() + "\n")
                    self.store._write_index()
            except (OSError, UnicodeError):
                raise MemoryError("无法更新情景记忆或索引；对话原文仍留在本地。") from None
            processed += len(batch)
            pending = pending[len(batch):]
        if progress:
            progress(processed, count)
        return self.snapshot()
