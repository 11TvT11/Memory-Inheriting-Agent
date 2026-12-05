"""Numbered local conversations, rolling episodic summaries, and a Markdown index."""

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
from typing import List, Tuple

MEMORY_DIR = Path(__file__).resolve().parents[1] / "memory"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Effectively no turn-count cap: the 10M token budget below drives compression.
RECENT_TURNS = 10_000
# Model context window in tokens. Compression only runs when a request would
# exceed this; local memory files are never truncated.
INPUT_BUDGET = 10_000_000
# Summaries are produced in small batches so each summarization call is bounded.
SUMMARY_BATCH_BUDGET = 18_000
# Maximum size of the rolling episode summary kept on disk.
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
    """A local session or memory operation could not be completed."""


def estimate_tokens(text):
    """Conservative heuristic for Chinese, ASCII text, and JSON; not a tokenizer."""
    return sum((len(part) + 2) // 3 if part.isascii() else 1 for part in TOKEN_PART.findall(text))


def _atomic_write(path, text, *, replace=True):
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as file:
            tmp = Path(file.name)
            file.write(text)
        if replace:
            os.replace(tmp, path)
        elif os.name == "nt":
            # On Windows rename fails if the destination already exists.
            os.rename(tmp, path)
        else:
            # Publish an immutable turn atomically without overwriting a parallel writer.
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
    """Validate the tool's replacement snapshot before committing it to disk."""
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
    """Session names travel into INDEX.md and the UI; keep them single-line and bounded."""
    if not isinstance(title, str):
        raise MemoryError("会话名称必须是文本。")
    title = title.strip()
    if len(title) > 120 or any(ord(char) < 32 for char in title):
        raise MemoryError("会话名称须为不超过 120 字符的单行文本。")
    return title


def _normalize_workspace(value):
    """Workspace roots are absolute directories; the callers verify existence."""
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
    def _mutation(self):
        self.root.mkdir(parents=True, exist_ok=True)
        _local_entry(self.root, stat.S_ISDIR)
        lock = self.root / ".session-lock"
        _local_entry(lock, stat.S_ISREG, optional=True)
        # OS-managed lock is released on process exit; never remove the lock file.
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
            with self._mutation():
                source = self.open_session(session_id)
                # Preserve the allocation watermark even for sessions created by older versions.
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
        with self._mutation():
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

    def info(self):
        """Current metadata (title, workspace, branch origin) for this session."""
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
            for (number,), path in sorted(self._files(self.raw, TURN_FILE)):
                if number > end:
                    messages = json.loads(path.read_text(encoding="utf-8"))
                    if number != end + len(turns) + 1 or not isinstance(messages, list) or not messages or not all(
                        isinstance(message, dict) for message in messages
                    ) or messages[0].get("role") != "user" or messages[-1].get("role") != "assistant":
                        raise ValueError("invalid turn archive")
                    turns.append((number, messages))
            return Snapshot(goal if goal.strip() != DEFAULT_GOAL.strip() else "", summary, end, turns)
        except (OSError, ValueError, UnicodeError):
            raise MemoryError("无法读取本地记忆：请检查会话文件是否完整。") from None

    def save_turn(self, expected_last, messages, goal=None):
        """Save a finished turn before applying the optional goal snapshot."""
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

    def compact(self, snapshot, count, summarize):
        """Summarize whole turns in batches; each successful batch is atomic."""
        pending = snapshot.turns[:count]
        summary = snapshot.summary
        while pending:
            batch, cost = [], 0
            for number, messages in pending:
                size = estimate_tokens(json.dumps(messages, ensure_ascii=False))
                if batch and cost + size > SUMMARY_BATCH_BUDGET:
                    break
                batch.append((number, messages))
                cost += size
            start, end = batch[0][0], batch[-1][0]
            summary = summarize(summary, batch)
            if not isinstance(summary, str) or not summary.strip() or estimate_tokens(summary) > EPISODE_LIMIT_TOKENS:
                raise MemoryError("情景摘要无效或过长，未替换对话原文。")
            try:
                with self.store._mutation():
                    latest = self.snapshot()
                    if latest.compacted_through != start - 1:
                        raise MemoryError("会话情景记忆已在其他窗口更新，请重试；原文仍留在本地。")
                    self.episodes.mkdir(exist_ok=True)
                    _atomic_write(self.episodes / f"{start:08}-{end:08}.md", summary.strip() + "\n")
                    self.store._write_index()
            except (OSError, UnicodeError):
                raise MemoryError("无法更新情景记忆或索引；对话原文仍留在本地。") from None
            pending = pending[len(batch):]
        return self.snapshot()
