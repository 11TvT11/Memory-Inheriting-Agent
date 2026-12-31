"""提供只读文本访问和白名单内的命令行操作，不允许执行任意命令。"""

import os
import hashlib
import re
import stat
import subprocess
import sys
import shutil
import unicodedata
from pathlib import Path, PureWindowsPath
from typing import NamedTuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAX_FILE_BYTES = 512 * 1024
MAX_TEXT = 1800
TEXT_EXTENSIONS = frozenset({
    ".md", ".txt", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml",
    ".ini", ".py", ".js", ".ts", ".jsx", ".tsx", ".css", ".html", ".htm", ".xml", ".svg", ".sql",
})
PRIVATE_DIRS = {"memory", "node_modules", "venv", "__pycache__", "secrets", "credentials"}
PRIVATE_NAME = re.compile(r"(?:^|[_. -])(?:secret[s]?|credential[s]?|password[s]?|token[s]?|private[_-]?key)(?:$|[_. -])", re.I)
SECRET_PATTERN = re.compile(
    r"-----BEGIN [^\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^\n]*PRIVATE KEY-----|\Z)"
    r"|\b(?:sk-[A-Za-z0-9_-]{10,}|gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|AKIA[A-Z0-9]{16})\b"
    r"|\bBearer[ \t]+[A-Za-z0-9._~-]{10,}"
    r"|\b(?:[A-Za-z0-9_]*(?:api[_-]?key|access[_-]?token|auth[_-]?token)|password|secret|token)[\"']?[ \t]*[:=][ \t]*"
    r"(?:\"[^\"\r\n]{4,}\"|'[^'\r\n]{4,}'|[^\s,}\]`\"']{4,})", re.I,
)
CLI_ACTIONS = (
    "list_directory", "file_info", "python_version", "git_version", "make_directory", "create_empty_file",
)
COPY_MAX_FILES = 2000


def _tool(name, description, properties, required):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required, "additionalProperties": False},
    }}


FILE_TOOL = _tool("read_local_file", "查看用户需要的工作区 UTF-8 文本文件，返回定位到的行；禁止读取秘密文件、会话记忆和工作区外路径。", {
    "path": {"type": "string", "description": "工作区相对路径，例如 README.md"},
    "start_line": {"type": "integer", "minimum": 1},
    "line_count": {"type": "integer", "minimum": 1, "maximum": 80},
}, ["path"])
CLI_TOOL = _tool("run_cli", "执行固定的工作区 CLI 操作，不接收任意命令。只读：列目录、文件信息、Python/Git 版本；创建单层目录或空 .txt/.md 文件须终端用户逐次确认。不支持删除、覆盖、运行脚本或网络命令。", {
    "action": {"type": "string", "enum": list(CLI_ACTIONS)},
    "path": {"type": "string", "description": "目录、文件或新建目标的工作区相对路径；版本操作不传路径。"},
    "filter": {"type": "string", "description": "可选；list_directory 时只返回名称包含该片段（不区分大小写）的条目。"},
}, ["action"])
COPY_EXTERNAL_TOOL = _tool("copy_external_readonly", "读取工作区外的本地文件或目录，并复制到工作区 imports/ 下。源路径只读；禁止删除源文件、覆盖目标、访问链接或凭据。复制前必须由用户逐次批准。", {
    "source": {"type": "string", "description": "工作区外的绝对文件或目录路径"},
    "destination": {"type": "string", "description": "imports/ 下的相对目标路径，例如 imports/2026晋升赛/portraits"},
}, ["source", "destination"])


class ToolError(Exception):
    """包含简短、便于用户理解的错误说明。"""


class Approval(NamedTuple):
    action: str
    path: str
    effect: str


def terminal_text(text):
    """移除控制字符，包括 ANSI 转义序列和双向文本控制符，同时保留排版。"""
    return "".join(char for char in text if char in "\n\t" or unicodedata.category(char) not in {"Cc", "Cf", "Cs", "Zl", "Zp"})


def contains_secret(text, secret=""):
    text = terminal_text(text)
    return bool((secret and secret in text) or SECRET_PATTERN.search(text))


def clean_output(text, secret="", max_chars=MAX_TEXT):
    text = terminal_text(text.replace("\r\n", "\n"))
    if secret:
        text = text.replace(secret, "[已隐藏凭据]")
    text = SECRET_PATTERN.sub("[已隐藏凭据]", text)
    return text[:max_chars]


def _denied_name(name):
    key = name.casefold()
    return (key.startswith(".") or key in PRIVATE_DIRS or PRIVATE_NAME.search(key) is not None
            or PureWindowsPath(key).suffix in {".key", ".pem", ".pfx", ".p12", ".kdbx", ".env"})


def _safe_path(root, value, *, new=False):
    if not isinstance(value, str) or not 1 <= len(value) <= 420 or value != terminal_text(value):
        raise ToolError("路径格式无效。")
    try:
        # 访问文件系统前，拒绝 UNC 路径、设备路径、驱动器相对路径、备用数据流和目录穿越。
        win = PureWindowsPath(value)
        if value.startswith(("\\", "//")) or win.is_reserved() or ":" in value or Path(value).is_absolute():
            raise ToolError("只接受工作区内的相对路径。")
        parts = value.replace("\\", "/").split("/") if value != "." else []
        if any(part in {"", ".", ".."} or part != part.strip() or part.endswith(".")
               or any(char in part for char in '<>|?*\"\n\t') or PureWindowsPath(part).is_reserved() for part in parts):
            raise ToolError("路径包含不受支持的组件。")
        if any(_denied_name(part) for part in parts):
            raise ToolError("隐藏、凭据或会话记忆路径不允许访问。")
        current = root.resolve(strict=True)
        if new and not parts:
            raise ToolError("请指定要新建的文件或目录名。")
        for index, part in enumerate(parts):
            parent = current
            current /= part
            if not parent.is_dir():
                raise ToolError("父目录不存在，或不允许访问；不能自动创建多级目录。")
            try:
                info = current.lstat()
            except FileNotFoundError:
                if new and index == len(parts) - 1:
                    return current, "/".join(parts)
                raise
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ToolError("不允许通过符号链接、联接点或重解析点访问文件。")
        if new:
            raise ToolError("目标已经存在，不会覆盖。")
        return current, "/".join(parts) or "."
    except (OSError, RuntimeError, ValueError):
        raise ToolError("找不到指定路径或当前进程无权访问。") from None


def read_local_file(path, start_line=1, line_count=40, *, root=PROJECT_ROOT, secret=""):
    if type(start_line) is not int or not 1 <= start_line <= MAX_FILE_BYTES or type(line_count) is not int or not 1 <= line_count <= 80:
        raise ToolError("行号和行数须为有效整数，单次最多 80 行。")
    file, relative = _safe_path(root, path)
    if contains_secret(relative, secret):
        raise ToolError("路径疑似包含凭据，未读取文件。")
    if file.suffix.casefold() not in TEXT_EXTENSIONS:
        raise ToolError("只能查看受支持的普通 UTF-8 文本文件。")
    try:
        info = file.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ToolError("只允许读取普通文本，不允许链接或重解析点。")
        with file.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened) or opened.st_nlink > 1:
                raise ToolError("文件在检查后发生变化，未读取内容。")
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ToolError("文件超过 512 KiB，未返回内容。")
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise ToolError("文件不是 UTF-8 文本。") from None
    except OSError:
        raise ToolError("无法读取该文件。") from None
    if "\x00" in text:
        raise ToolError("文件含二进制数据，未返回内容。")
    if contains_secret(text, secret):
        raise ToolError("文件可能含凭据，未把内容发送给模型。")
    lines = text.splitlines()
    selected = "\n".join(lines[start_line - 1:start_line - 1 + line_count])
    return {"path": clean_output(relative, secret, 420), "file_version": hashlib.sha256(data).hexdigest(), "start_line": start_line, "total_lines": len(lines),
            "truncated": len(selected) > MAX_TEXT or start_line - 1 + line_count < len(lines),
            "content": clean_output(selected, secret)}


def copy_external_readonly(source, destination, *, approve=None, root=PROJECT_ROOT, secret=""):
    """将外部普通文件复制到 imports 目录，保留源文件且不覆盖已有目标。"""
    if not isinstance(source, str) or not Path(source).is_absolute() or len(source) > 2048:
        raise ToolError("源路径必须是工作区外的绝对路径。")
    if not isinstance(destination, str) or not destination.startswith("imports/"):
        raise ToolError("目标路径必须位于 imports/ 目录内。")
    try:
        src = Path(source).resolve(strict=True)
        if src == root.resolve() or root.resolve() in src.parents:
            raise ToolError("源路径已经在工作区内，请使用工作区内的文件工具。")
        if src.is_symlink() or getattr(src.lstat(), "st_file_attributes", 0) & 0x400:
            raise ToolError("不允许复制符号链接或联接点。")
        parts = destination.replace("\\", "/").split("/")
        if any(not part or part in {".", ".."} or _denied_name(part) or part != part.strip()
               or any(char in part for char in '<>|?*"\n\t') for part in parts):
            raise ToolError("目标路径包含不受支持的组件。")
        dst = (root / Path(*parts)).resolve()
        imports_root = (root / "imports").resolve()
        if imports_root not in [dst, *dst.parents]:
            raise ToolError("目标路径必须位于 imports/ 目录内。")
        relative = "/".join(parts)
        files = [src] if src.is_file() else [p for p in src.rglob("*") if p.is_file()]
        if len(files) > COPY_MAX_FILES:
            raise ToolError("文件数量超过上限，未复制。")
        for item in files:
            if item.is_symlink() or _denied_name(item.name) or contains_secret(str(item), secret):
                raise ToolError("源目录包含链接、隐藏文件或疑似凭据，未复制。")
        effect = f"只读复制 {len(files)} 个文件到 {dst}，不删除源文件且不覆盖目标"
        if approve is None or approve(Approval("copy_external_readonly", str(dst), effect)) is not True:
            return {"status": "denied", "message": "未获得本次确认；没有复制文件。"}
        if dst.exists():
            raise ToolError("目标已经存在，不会覆盖。")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, dst)
        else:
            shutil.copytree(src, dst, copy_function=shutil.copy2)
        return {"status": "copied", "source": str(src), "destination": relative, "files": len(files)}
    except ToolError:
        raise
    except (OSError, shutil.Error):
        raise ToolError("复制失败，源文件未被删除。") from None


def _versions(action, secret):
    if action == "python_version":
        argv = [sys.executable, "-I", "-S", "--version"]
    else:
        if os.name == "nt":
            bases = (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"))
            candidates = [Path(base) / "Git/cmd/git.exe" for base in bases if base and Path(base).is_absolute()]
        else:
            candidates = [Path("/usr/bin/git"), Path("/usr/local/bin/git")]
        git = next((item for item in candidates if item.is_file()), None)
        if git is None:
            raise ToolError("未在系统安装目录找到 Git。")
        argv = [str(git), "--version"]
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
    try:
        result = subprocess.run(argv, cwd=str(Path(argv[0]).parent), env=env, shell=False, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5, check=False)
    except subprocess.TimeoutExpired:
        raise ToolError("版本查询超时。") from None
    except OSError:
        raise ToolError("当前环境无法启动版本查询进程。") from None
    if result.returncode != 0:
        raise ToolError("版本查询未成功退出。")
    output = (result.stdout or result.stderr).decode("utf-8", errors="replace").strip()
    prefix = "Python " if action == "python_version" else "git version "
    if len(output) > 100 or not re.fullmatch(re.escape(prefix) + r"[0-9][A-Za-z0-9.()+ _-]*", output):
        raise ToolError("版本查询输出不符合预期，已拦截。")
    return {"action": action, "output": clean_output(output, secret, 100)}


def run_cli(action, path=None, *, filter=None, approve=None, root=PROJECT_ROOT, secret=""):
    if not isinstance(action, str) or action not in CLI_ACTIONS:
        raise ToolError("此操作不在 CLI 白名单，已拦截。不会请求确认或运行命令。")
    if filter is not None:
        if action != "list_directory":
            raise ToolError("只有列目录可以按名称筛选。")
        if (not isinstance(filter, str) or not 1 <= len(filter) <= 60
                or any(ord(char) < 32 for char in filter)):
            raise ToolError("筛选片段须为不超过 60 字符的单行文本。")
    if action in {"python_version", "git_version"}:
        if path is not None:
            raise ToolError("版本查询不接受路径或额外参数。")
        return _versions(action, secret)
    if action == "list_directory" and path is None:
        path = "."
    needs_confirmation = action in {"make_directory", "create_empty_file"}
    target, relative = _safe_path(root, path, new=needs_confirmation)
    if contains_secret(relative, secret):
        raise ToolError("路径疑似包含凭据，已拦截。")
    if needs_confirmation:
        if action == "create_empty_file" and target.suffix.casefold() not in {".txt", ".md"}:
            raise ToolError("只能新建空 .txt 或 .md 文件；禁止覆盖和新建可执行文件。")
        effect = "新建一个目录，不会创建父目录" if action == "make_directory" else "新建一个空文本文件，不会覆盖现有文件"
        if approve is None or approve(Approval(action, str(target), effect)) is not True:
            return {"status": "denied", "message": "未获得本次终端确认；没有执行写入。"}
        # 用户交互确认后重新校验，确保实际目标与确认时完全一致。
        checked, _ = _safe_path(root, path, new=True)
        if checked != target:
            raise ToolError("确认后目标路径发生变化，未执行。")
        try:
            if action == "make_directory":
                target.mkdir()
            else:
                with target.open("xb"):
                    pass
        except PermissionError as exc:
            code = getattr(exc, "winerror", None) or exc.errno
            raise ToolError(f"当前服务进程无法写入工作区（权限错误 {code}）。请检查目录权限及启动服务的账户。") from None
        except OSError:
            raise ToolError("无法创建目标；未覆盖已有文件。") from None
        return {"status": "created", "path": relative, "action": action}
    try:
        if action == "file_info":
            info = target.stat()
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ToolError("只支持普通文件或目录。")
            return {"path": relative, "type": "directory" if stat.S_ISDIR(info.st_mode) else "file", "size_bytes": info.st_size}
        if not target.is_dir():
            raise ToolError("指定路径不是目录。")
        entries, used, truncated = [], 0, False
        for count, item in enumerate(target.iterdir()):
            if count >= 1000:
                truncated = True
                break
            if _denied_name(item.name) or contains_secret(item.name, secret):
                continue
            if filter is not None and filter.casefold() not in item.name.casefold():
                continue
            info = item.lstat()
            if getattr(info, "st_file_attributes", 0) & 0x400 or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                continue
            name = clean_output(item.name + ("/" if stat.S_ISDIR(info.st_mode) else ""), secret, 160)
            if len(entries) >= 40 or used + len(name) > 1100:
                truncated = True
                break
            entries.append(name)
            used += len(name)
        return {"path": relative, "entries": sorted(entries), "truncated": truncated}
    except OSError:
        raise ToolError("无法查看指定路径。") from None
