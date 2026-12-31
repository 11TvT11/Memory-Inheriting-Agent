"""提供逐次人工审批的源码编辑功能和固定的项目测试入口。"""

import difflib
import hashlib
import os
import re
import stat
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path, PurePosixPath
from threading import Lock
from time import monotonic

if __package__:
    from .safe_tools import (Approval, PROJECT_ROOT, TEXT_EXTENSIONS, ToolError, _safe_path, clean_output,
                             contains_secret, terminal_text)
else:
    from safe_tools import (Approval, PROJECT_ROOT, TEXT_EXTENSIONS, ToolError, _safe_path, clean_output,
                            contains_secret, terminal_text)

_MAX_SOURCE_BYTES = 64 * 1024
_MAX_SOURCE_LINES = 2000
# 给源码和逐行差异标记留足空间，仍须完整展示并取得本次批准。
_MAX_APPROVAL_CHARS = 2 * _MAX_SOURCE_BYTES + 2 * _MAX_SOURCE_LINES * 20 + 2048
_MAX_CAPTURE_BYTES = 64 * 1024
_MAX_OUTPUT_CHARS = 3000
_MAX_SCAN_ENTRIES = 512
_MAX_SCAN_BYTES = 8 * 1024 * 1024
_TEST_TIMEOUT = 45
_WRITE_LOCK = Lock()
_MODULE = re.compile(r"[a-z_][a-z0-9_]*\.py\Z")
_PROTECTED = frozenset({
    "__init__.py", "__main__.py", "agent.py", "dev_tools.py", "safe_tools.py", "web.py",
    "memory.py", "executions.py", "provider.py", "prompts.py", "context_manager.py",
    "tool_registry.py", "task_run.py", "tool_results.py", "result_router.py", "web_search.py", "web_fetch.py", "haojiao.py",
})

EDIT_TOOL = {"type": "function", "function": {
    "name": "edit_code",
    "description": (
        "新建或精确修改文本文件；每次向用户显示完整差异并单独确认，不会运行代码。"
        "会话工作区是项目目录时，只能改 chat_agent/feature_*.py、部分 chat_agent/table_tools/*.py 和 tests/test_*.py；"
        "工作区是其他目录时，可在工作区内创建或修改任意文本文件（.json、.md、.txt、.py、.csv、.tsv 等，禁止隐藏/凭据/二进制路径），"
        "包括 brief.json 这类配置，不需要用户先手动建空文件。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "工作区相对文件路径，父目录必须已存在。"},
            "old_text": {"type": "string", "description": "修改时必填，必须精确且唯一匹配（包括空白和换行）；新建时省略。"},
            "new_text": {"type": "string", "description": "完整新文件或替换内容；可用空字符串删除匹配片段。"},
        },
        "required": ["path", "new_text"],
        "additionalProperties": False,
    },
}}
WRITE_TOOL = {"type":"function","function":{
    "name":"write_code",
    "description":"仅新建代码文件。父目录须存在，按工作区写入范围逐次审批完整差异。已有文件请用 edit_code。不会执行代码。",
    "parameters":{"type":"object","properties":{
        "path":{"type":"string","description":"工作区相对文件路径"},
        "content":{"type":"string","description":"新文件的完整源码"}},
        "required":["path","content"],"additionalProperties":False}}}


def write_code(path, content, *, approve=None, secret="", root=PROJECT_ROOT, policy="project"):
    """只允许独占创建，复用编辑工具的路径检查、差异审批和写入前复核。"""
    if not isinstance(content,str) or not content.strip():
        raise ToolError("请提供非空的完整源码。")
    return _change_code(path, None, content, approve, secret, root, policy, "write_code")


TEST_TOOL = {"type": "function", "function": {
    "name": "run_project_tests",
    "description": (
        "经用户单独确认后运行固定的 unittest discover -s tests；不接受命令、路径或选项。"
        "会以本地用户权限运行工作区的测试及其导入的 Python 代码，并非隔离沙箱。"
    ),
    "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
}}

# 使用 -I -S 启动解释器，排除用户包目录、.pth 文件、Python 环境选项和当前目录的隐式导入。
# 先导入标准库测试运行器，再显式加入项目目录和依赖安装路径。
# 下方 unittest 的位置参数固定不变。
_TEST_BOOTSTRAP = """\
import os
import sys
import unittest
sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
install_dirs = sys.argv[1].split(os.pathsep)
del sys.argv[1]
sys.path.extend([os.getcwd(), *install_dirs])
unittest.main(module=None)
"""


def _display_path(path, secret):
    text = str(path)
    if text != terminal_text(text) or contains_secret(text, secret):
        raise ToolError("目标路径包含不支持的字符或疑似凭据。")
    return text


def _edit_target(root, path, create, secret, policy="project"):
    if not isinstance(path, str) or not 1 <= len(path) <= 420:
        raise ToolError("路径格式无效。")
    *dirs, name = path.replace("\\", "/").casefold().split("/")
    if policy == "workspace":
        # 在应用自身源码目录之外，编辑范围覆盖整个会话工作区，
        # 但仅限文本文件，且禁止访问隐藏路径和凭据路径。
        if not dirs and not name:
            raise ToolError("请指定工作区内的文件路径。")
        if PurePosixPath(name).suffix not in TEXT_EXTENSIONS:
            raise ToolError("工作区内只允许编辑文本文件。")
    else:
        in_scope = (dirs == ["chat_agent"] and name.startswith("feature_")) or (
            dirs == ["chat_agent", "table_tools"]
        ) or (dirs == ["tests"] and name.startswith("test_"))
        if not in_scope or not _MODULE.fullmatch(name) or name in _PROTECTED:
            raise ToolError("仅允许修改开发源码和测试的指定范围；不能修改应用的受保护文件。")
    target, relative = _safe_path(root, path, new=create)
    _display_path(target, secret)
    return target, relative


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not getattr(info, "st_file_attributes", 0) & 0x400


def _identity(info):
    return (info.st_dev, info.st_ino)


def _file_state(info):
    return (_identity(info), info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_source(target):
    info = target.lstat()
    if not _regular(info):
        raise ToolError("只能修改普通文件，不支持硬链接或重解析点。")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(target, flags), "rb") as source:
        opened = os.fstat(source.fileno())
        if not _regular(opened) or _file_state(opened) != _file_state(info):
            raise ToolError("文件在检查后发生变化，未读取或写入。")
        data = source.read(_MAX_SOURCE_BYTES + 1)
        if _file_state(opened) != _file_state(os.fstat(source.fileno())):
            raise ToolError("文件在读取时发生变化，未写入。")
    if len(data) > _MAX_SOURCE_BYTES:
        raise ToolError("源码超过单次编辑上限（64 KiB）。")
    try:
        return info, data.decode("utf-8")
    except UnicodeError:
        raise ToolError("只能编辑 UTF-8 源码。") from None


def _source_bytes(text, secret):
    if not isinstance(text, str):
        raise ToolError("编辑内容必须为文本。")
    if len(text) > _MAX_SOURCE_BYTES or text.count("\n") > _MAX_SOURCE_LINES:
        raise ToolError("源码超过单次编辑上限（64 KiB / 2000 行）。")
    normalized = text.replace("\r\n", "\n")  # 仅用于校验，写入时保留原始字节。
    if terminal_text(normalized) != normalized:
        raise ToolError("源码含不可见控制字符，无法安全展示完整差异。")
    if contains_secret(normalized, secret):
        raise ToolError("源码疑似包含凭据，未展示差异或写入。")
    data = text.encode("utf-8")
    if len(data) > _MAX_SOURCE_BYTES:
        raise ToolError("源码超过单次编辑上限（64 KiB）。")
    return data


def _diff(relative, original, updated, create, secret):
    previous = "/dev/null" if create else f"a/{relative}"
    current = f"b/{relative}"
    text = "新建（不会覆盖）" if create else "精确替换（只修改下列内容）"
    text += "；仅写入，不运行代码。以后导入该文件时，代码可能被执行。"
    lines = [text, "\n"]
    size = len(text) + 1
    delta = difflib.unified_diff(original.splitlines(True), updated.splitlines(True), previous, current)
    if create and not updated:
        delta = [f"--- {previous}\n", f"+++ {current}\n"]
    for line in delta:
        if line.endswith("\r\n"):
            line = line[:-2] + "\n\\ 行尾为 CRLF\n"
        elif not line.endswith("\n"):
            line += "\n\\ 文件末尾无换行符\n"
        size += len(line)
        if size > _MAX_APPROVAL_CHARS:
            raise ToolError("完整差异超过审批显示上限；请缩小本次修改。")
        lines.append(line)
    effect = "".join(lines)
    if contains_secret(effect, secret):
        raise ToolError("差异疑似包含凭据，未展示差异或写入。")
    return effect


def edit_code(path, old_text=None, new_text='', *, approve=None, secret='', root=PROJECT_ROOT, policy="project"):
    """逐次审批差异后，创建新文件或替换唯一匹配的文本片段。"""
    return _change_code(path, old_text, new_text, approve, secret, root, policy, "edit_code")


def _change_code(path, old_text, new_text, approve, secret, root, policy, operation):
    denied = {"status": "denied", "message": "未获得本次用户确认；没有执行写入。"}
    if not callable(approve):
        return denied
    if policy not in ("project", "workspace"):
        raise ToolError("编辑范围无效。")
    create = old_text is None
    try:
        target, relative = _edit_target(root, path, create, secret, policy)
        parent = _identity(target.parent.stat())
        _source_bytes(new_text, secret)
        if create:
            info, original, updated = None, "", new_text
        else:
            if not isinstance(old_text, str) or not old_text:
                raise ToolError("修改现有文件必须提供非空的精确旧文本。")
            _source_bytes(old_text, secret)
            info, original = _read_source(target)
            _source_bytes(original, secret)
            position = original.find(old_text)
            if position < 0 or original.find(old_text, position + 1) >= 0:
                raise ToolError("旧文本必须精确且唯一匹配；未执行写入。")
            updated = original[:position] + new_text + original[position + len(old_text):]
            if updated == original:
                raise ToolError("文本没有变化，无需写入。")
        content = _source_bytes(updated, secret)
        effect = _diff(relative, original, updated, create, secret)
    except OSError:
        raise ToolError("无法检查目标文件，未执行写入。") from None

    if approve(Approval(operation, str(target), effect)) is not True:
        return denied

    def recheck():
        checked, _ = _edit_target(root, path, create, secret, policy)
        if checked != target or _identity(checked.parent.stat()) != parent:
            raise ToolError("审批后目标路径发生变化，未执行写入。")
        if not create:
            now, text = _read_source(checked)
            if text != original or _file_state(now) != _file_state(info):
                raise ToolError("审批后文件已改变，未执行写入。")

    with _WRITE_LOCK:
        try:
            recheck()
            if create:
                with target.open("xb") as stream:
                    stream.write(content)
            else:
                # 在目标文件旁准备临时文件，确认原文件仍与审批时一致后再原子替换。
                # 检查和替换这两步并非文件系统级的原子比较并交换操作。
                staged = None
                try:
                    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".agent-edit-", delete=False) as stream:
                        staged = Path(stream.name)
                        stream.write(content)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.chmod(staged, stat.S_IMODE(info.st_mode))
                    recheck()
                    os.replace(staged, target)
                    staged = None
                finally:
                    if staged is not None:
                        staged.unlink(missing_ok=True)
        except PermissionError:
            raise ToolError("服务进程没有该目录的写权限（目录只读、被占用，或服务是被沙箱/受限账户启动的）。"
                            "请在普通终端重启服务后重试。") from None
        except OSError:
            raise ToolError("无法完成已批准的写入，请检查目标文件状态。") from None
    return {"status": "created" if create else "updated", "path": relative, "action": operation}


def _test_location(root, secret):
    workspace, _ = _safe_path(root, ".")
    tests, _ = _safe_path(root, "tests")
    _display_path(tests, secret)
    try:
        root_info, test_info = workspace.stat(), tests.lstat()
        if not stat.S_ISDIR(test_info.st_mode) or getattr(test_info, "st_file_attributes", 0) & 0x400:
            raise ToolError("找不到项目 tests 目录。")
        return workspace, _identity(root_info), _identity(test_info)
    except OSError:
        raise ToolError("无法检查项目 tests 目录。") from None


def _test_manifest(workspace):
    """计算项目源码和测试文件的指纹，排除依赖及运行时数据。"""
    pending = [workspace]
    manifest = {}
    entries, scanned = 0, 0
    try:
        while pending:
            directory = pending.pop()
            if directory != workspace:
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ToolError("测试源码目录中不允许使用链接或重解析点。")
                manifest[directory.relative_to(workspace)] = _identity(info)
            for path in directory.iterdir():
                entries += 1
                if entries > _MAX_SCAN_ENTRIES:
                    raise ToolError("工作区测试源码路径过多，无法检查审批前后的变化。")
                if path.name.startswith(".") or path.name == "__pycache__":
                    continue
                if directory == workspace and path.name not in {"tests", "chat_agent"} and path.suffix != ".py":
                    continue
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ToolError("测试源码路径中不允许使用链接或重解析点。")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif path.suffix == ".py":
                    if not _regular(info) or scanned + info.st_size > _MAX_SCAN_BYTES:
                        raise ToolError("测试源码过大，或不是普通文件。")
                    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                    with os.fdopen(os.open(path, flags), "rb") as stream:
                        opened = os.fstat(stream.fileno())
                        if _file_state(info) != _file_state(opened):
                            raise ToolError("检查测试源码时文件发生变化。")
                        data = stream.read(info.st_size + 1)
                        if len(data) != info.st_size or _file_state(info) != _file_state(os.fstat(stream.fileno())):
                            raise ToolError("检查测试源码时文件发生变化。")
                    scanned += len(data)
                    manifest[path.relative_to(workspace)] = (_file_state(info), hashlib.sha256(data).digest())
    except OSError:
        raise ToolError("无法检查工作区测试源码。") from None
    return manifest


def _test_command():
    executable = Path(sys.executable)
    if not executable.is_absolute() or not executable.is_file():
        raise ToolError("找不到当前应用的 Python 解释器。")
    libraries = dict.fromkeys(sysconfig.get_path(key) for key in ("purelib", "platlib"))
    libraries = os.pathsep.join(p for p in libraries if p and Path(p).is_absolute())
    return [str(executable), "-I", "-S", "-B", "-u", "-c", _TEST_BOOTSTRAP, libraries, "discover", "-s", "tests"]


def _wait_for_tests(process, capture):
    deadline = monotonic() + _TEST_TIMEOUT
    while True:
        if os.fstat(capture.fileno()).st_size > _MAX_CAPTURE_BYTES:
            stopped = "output_limit"
            break
        remaining = deadline - monotonic()
        if remaining <= 0:
            stopped = "timeout"
            break
        try:
            return process.wait(timeout=min(0.1, remaining)), None
        except subprocess.TimeoutExpired:
            pass
    # 这些限制只适用于直接启动的测试进程，无法约束测试自行启动的其他进程。
    process.kill()
    return process.wait(timeout=5), stopped


def run_project_tests(*, approve=None, secret='', root=PROJECT_ROOT):
    """获得明确批准后，运行一次现有的本地 unittest 测试套件。"""
    denied = {"status": "denied", "message": "未获得本次用户确认；没有运行测试。"}
    if not callable(approve):
        return denied
    location = _test_location(root, secret)
    workspace = location[0]
    manifest = _test_manifest(workspace)
    command = _test_command()
    effect = (
        "固定运行 unittest discover -s tests（不接收额外命令或参数）。"
        "它会以当前本地用户的操作系统权限执行工作区现有测试（包括编辑过的内容）和导入的 Python 代码；"
        "不在隔离沙箱中，代码可能访问文件、网络或启动进程。即使不继承凭据环境，也请先审查代码。"
        f"直接测试进程的时间上限为 {_TEST_TIMEOUT} 秒。"
    )
    if approve(Approval("run_project_tests", str(workspace / "tests"), effect)) is not True:
        return denied
    if _test_location(root, secret) != location or _test_manifest(workspace) != manifest:
        raise ToolError("审批后测试目录或项目源码已改变，未运行测试。")

    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    try:
        # 使用匿名或自动删除的临时文件，避免进程输出无限占用内存。
        # 父进程定期检查文件大小，只读取限定长度的开头部分。
        with tempfile.TemporaryFile(mode="w+b") as capture:
            process = subprocess.Popen(command, cwd=str(workspace), env=env, shell=False, stdin=subprocess.DEVNULL,
                                       stdout=capture, stderr=subprocess.STDOUT)
            try:
                returncode, stopped = _wait_for_tests(process, capture)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            capture.seek(0)
            data = capture.read(_MAX_CAPTURE_BYTES + 1)
    except (OSError, subprocess.TimeoutExpired):
        raise ToolError("当前环境无法启动或结束固定测试进程。") from None

    truncated = len(data) > _MAX_CAPTURE_BYTES or stopped == "output_limit"
    if len(data) > _MAX_CAPTURE_BYTES:
        # 截断的行可能包含部分凭据，不予显示。
        data = data[:_MAX_CAPTURE_BYTES]
        data = data[:data.rfind(b"\n") + 1]
    output = clean_output(data.decode("utf-8", errors="replace"), secret, _MAX_CAPTURE_BYTES * 4)
    result = {"status": "passed" if returncode == 0 else "failed", "returncode": returncode,
              "output": output[:_MAX_OUTPUT_CHARS], "truncated": truncated or len(output) > _MAX_OUTPUT_CHARS}
    if stopped == "timeout":
        result.update(status="timeout", message="测试超时，已停止直接测试进程。")
    elif stopped == "output_limit":
        result.update(status="failed", message="测试输出超出上限，已停止直接测试进程。")
    return result
