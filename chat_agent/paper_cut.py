"""Approval-gated paper-cut runner. Path and process limits are not an OS sandbox."""

import hashlib
import hmac
import json
import logging
import math
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path

if __package__:
    from .safe_tools import Approval, PROJECT_ROOT, ToolError, _safe_path, _tool, clean_output, contains_secret
else:
    from safe_tools import Approval, PROJECT_ROOT, ToolError, _safe_path, _tool, clean_output, contains_secret

log = logging.getLogger("chat_agent.paper_cut")

ACTIONS = ("status", "preflight", "build", "demo", "render")
VERSION = "0.8.194"
JOBS = "outputs/paper-cut"
SKILL = "skills/paper-cut"
JOB_ID = re.compile(r"[0-9a-f]{32}")
MEDIA_IMAGE = {".png", ".jpg", ".jpeg", ".webp"}
MEDIA_AUDIO = {".wav", ".m4a", ".mp3"}
TEMPLATE_NAMES = (
    "build.py", "art.py", "draw.py", "index.html.in", "stock.json", "stage.js",
    "choreography.js", "page-edge.js", "radar-paper.js", "verify.cjs",
)
FONT_FILES = ("msyh.ttc", "msyhbd.ttc", "arialbd.ttf", "consola.ttf", "consolab.ttf",
              "impact.ttf", "bahnschrift.ttf", "georgiab.ttf", "georgiai.ttf")
MAX_BRIEF = 256 * 1024
MAX_FILE = 192 * 1024**2
MAX_INPUT = 512 * 1024**2
MAX_PROJECT = 1024**3
MAX_VIDEO = 1024**3
MAX_FILES = 2500
MAX_TEAMS = 48
MAX_PLAYERS = 240
MAX_SELECTED = 80
MAX_FRAMES = 30 * 60 * 5
MAX_LOG = 512 * 1024
LIMITS = {"preflight": 120, "demo_input": 40, "build": 480, "geometry": 60,
          "check": 180, "render": 1800, "ffprobe": 180}
RENDER_ARGS = ("render", ".", "--experimental-fast-capture=false", "--workers", "2", "--fps", "30",
               "--quality", "looks", "--strict", "--no-best-effort", "--output", "paper-cut.mp4")
# Python isolated mode drops the script directory; only add the frozen template or demo directory.
PYTHON_ENTRY = "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name='__main__')"
NOTICE = "本地执行并非操作系统沙箱：获准的模板、运行时和浏览器代码以当前用户权限运行。"

PAPER_CUT_TOOL = _tool("run_paper_cut", (
    "本地立体剪纸雷达视频：status 只检查文件不运行代码；preflight/build 接受工作区内任意目录下的 brief.json 及同目录素材"
    "（不再要求 imports/）；demo 仅生成明确标注的虚构项目。构建含两张封面与 Node 几何检查，不会导出视频。"
    "用户查看工程/封面后，对自己的 job_id 单独批准 render，可用 output 指定成片复制到的目录；仅使用现有固定版本运行时，无自动安装。"
    "除 status 外均须用户确认，不是操作系统沙箱。"
), {
    "action": {"type": "string", "enum": list(ACTIONS)},
    "brief": {"type": "string", "description": "真实制作清单的工作区相对路径，例如 2-1/2026/晋升赛/brief.json；素材与它同目录。仅 preflight/build 使用。"},
    "job_id": {"type": "string", "description": "本工具已构建的 32 位小写十六进制任务 ID，仅 status/render 使用。"},
    "output": {"type": "string", "description": "可选，仅 render：把成片复制到该工作区相对目录（会创建目录，不覆盖同名文件）。"},
    "assets": {"type": "string", "description": "可选：素材基准目录（工作区相对）；brief 里的图片/音频路径相对它解析，省略时相对 brief 所在目录。"},
}, ["action"])


class _Blocked(ToolError):
    """Operational blocker (not an invalid tool call)."""


def _state(info):
    # Windows fstat reports a different ctime than lstat on some NTFS files.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, None if os.name == "nt" else info.st_ctime_ns,
            getattr(info, "st_file_attributes", 0))


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not getattr(info, "st_file_attributes", 0) & 0x400


def _directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ToolError("只允许使用普通目录，不支持链接或重解析点。")
    return path


@contextmanager
def _open_file(path, limit, *, expected=None):
    info = path.lstat()
    if not _regular(info) or not 0 < info.st_size <= limit:
        raise ToolError("只允许非空、大小合规的普通文件，不允许链接或重解析点。")
    if expected is not None and _state(info) != expected:
        raise ToolError("文件在检查或审批后发生变化，未继续执行。")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if _state(os.fstat(stream.fileno())) != _state(info):
            raise ToolError("打开前文件发生变化，未继续执行。")
        yield stream, info
        if _state(os.fstat(stream.fileno())) != _state(info):
            raise ToolError("读取时文件发生变化，未继续执行。")


def _read(path, limit):
    with _open_file(path, limit) as (stream, info):
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ToolError("文件大小发生变化，未继续执行。")
        return data


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _finite(value):
    n = float(value)
    if not math.isfinite(n):
        raise ValueError("non-finite JSON number")
    return n


def _json(data):
    try:
        value = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_pairs,
                           parse_float=_finite, parse_constant=_finite)
        if not isinstance(value, dict):
            raise ValueError("object required")
        return value
    except (UnicodeError, ValueError, RecursionError):
        raise ToolError("需要有效的 UTF-8 JSON 对象；不允许重复字段或非有限数值。") from None


def _transfer(source, limit, target=None, *, expected=None):
    """Hash or copy exactly one regular bounded file; never overwrite a destination."""
    with _open_file(source, limit, expected=expected) as (reader, info):
        digest = hashlib.sha256()
        remaining = info.st_size

        def consume(writer):
            nonlocal remaining
            while remaining:
                chunk = reader.read(min(1024**2, remaining))
                if not chunk:
                    raise ToolError("读取时文件被截断，未继续执行。")
                remaining -= len(chunk)
                digest.update(chunk)
                if writer is not None:
                    writer.write(chunk)

        if target is None:
            consume(None)
        else:
            with target.open("xb") as writer:
                consume(writer)
        return info.st_size, digest.hexdigest()


def _checked_path(root, relative, secret):
    path, rel = _safe_path(root, relative)
    if contains_secret(rel, secret):
        raise ToolError("路径疑似含凭据，已拦截。")
    return path


def _stage_resource(source, target, limit):
    """Copy one app-shipped runtime file (for example gsap.min.js).

    Package managers and updaters may hardlink these files, so the strict
    user-content rule (a single link only) cannot apply to them. The source is a
    fixed path resolved by _resources(), not a value taken from the brief.
    """
    source = Path(source)
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise ToolError(f"运行时资源不可用：{source.name}")
    data = source.read_bytes()
    if len(data) != info.st_size:
        raise ToolError(f"运行时资源在读取时发生变化：{source.name}")
    with target.open("xb") as stream:
        stream.write(data)


def _validate_asset(brief_dir, name, suffixes, secret):
    if not isinstance(name, str) or "\\" in name or Path(name).suffix.lower() not in suffixes:
        raise ToolError("素材路径必须使用正斜杠，且为允许的本地图片或音频格式。")
    try:
        path = _checked_path(brief_dir, name, secret)
    except ToolError as exc:
        raise ToolError(f"找不到素材 {name}；当前基准目录是 {brief_dir}。"
                        f"素材分散在多个目录时请用 assets 指定基准目录（例如 assets=\".\" 表示工作区根），"
                        f"并把清单里的路径写成工作区相对路径。原始错误：{exc}") from None
    extension = path.suffix.lower()
    limit = 48 * 1024**2 if extension in MEDIA_IMAGE else MAX_FILE
    with _open_file(path, limit) as (stream, info):
        signature = stream.read(16)
        valid = {
            ".png": signature.startswith(b"\x89PNG\r\n\x1a\n"),
            ".jpg": signature.startswith(b"\xff\xd8\xff"),
            ".jpeg": signature.startswith(b"\xff\xd8\xff"),
            ".webp": signature.startswith(b"RIFF") and signature[8:12] == b"WEBP",
            ".wav": signature[:4] in (b"RIFF", b"RF64") and signature[8:12] == b"WAVE",
            ".m4a": signature[4:8] == b"ftyp",
            ".mp3": signature.startswith(b"ID3") or (len(signature) >= 2 and signature[0] == 255
                                                     and signature[1] & 0xe6 == 0xe2),
        }[extension]
        if not valid:
            raise ToolError("素材内容与扩展名不符；不接受播放列表或其他外部引用格式。")
        return path, limit, _state(info)


def _brief_inputs(path, secret, base=None):
    brief_data = _read(path, MAX_BRIEF)
    if contains_secret(brief_data.decode("utf-8-sig", errors="replace"), secret):
        raise ToolError("制作清单疑似包含凭据，未执行；只应包含赛事资料和本地素材路径。")
    d = _json(brief_data)
    teams, players, selected = (d.get(k) for k in ("teams", "players", "selectedTeams"))
    if (type(d.get("version")) is not int or d["version"] != 1
            or not isinstance(teams, list) or not 1 <= len(teams) <= MAX_TEAMS
            or not isinstance(players, list) or not 4 <= len(players) <= MAX_PLAYERS
            or not isinstance(selected, list) or not 1 <= len(selected) <= MAX_TEAMS
            or not all(isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9_]{1,6}", t) for t in selected)
            or not all(isinstance(item, dict) for item in teams + players)
            or not isinstance(d.get("axes"), list) or len(d["axes"]) != 6
            or "audio" not in d):
        raise ToolError("清单须为 v1，含完整六轴、队伍、出片名单、至少四名选手和明确音频/静音；也不得超出批次上限。")
    chosen = sum(isinstance(p.get("team"), str) and p["team"] in selected for p in players)
    if not 1 <= chosen <= MAX_SELECTED:
        raise ToolError(f"一次任务须选择 1–{MAX_SELECTED} 名选手。")
    shots = d.get("shotFrames", {})
    defaults = {"teamintro": 72, "top1photo": 72, "top1radar": 90, "player": 90}
    if not isinstance(shots, dict) or any(k not in defaults or type(n) is not int or not 54 <= n <= MAX_FRAMES
                                          for k, n in shots.items()):
        raise ToolError("镜头帧数超出范围或包含未知镜头。")
    defaults.update(shots)
    # At most seven different people can be first without ties, but ties may make every
    # selected player a highlight. Compute the same title predicate after basic shape checks.
    if not all(isinstance(p.get("vals"), list) and len(p["vals"]) == 6 and
               all(type(v) in (int, float) and 0 <= v <= 10**9 for v in p["vals"]) for p in players):
        raise ToolError("每位选手须提供范围内的六项 JSON 数字。")
    maxima = tuple(max(p["vals"][i] for p in players) for i in range(6))
    hot = sum((p.get("compRank") == 1 or any(v == top for v, top in zip(p["vals"], maxima)))
              for p in players if isinstance(p.get("team"), str) and p["team"] in selected)
    frames = len(selected) * defaults["teamintro"] + hot * (defaults["top1photo"] + defaults["top1radar"]) + (chosen - hot) * defaults["player"]
    if frames > MAX_FRAMES:
        raise ToolError("固定 30fps 的本地批次最多五分钟；请缩小本次队伍范围。")
    assets = {}

    def asset(name, formats):
        entry = _validate_asset(base or path.parent, name, formats, secret)
        assets[name] = entry

    for team in teams:
        if "logo" in team:
            asset(team["logo"], MEDIA_IMAGE)
        elif team.get("id") in selected:
            raise ToolError("出片队伍必须提供本地透明队徽。")
    for player in players:
        for key in ("portrait", "highlight"):
            if key in player:
                asset(player[key], MEDIA_IMAGE)
        if player.get("team") in selected and "portrait" not in player:
            raise ToolError("出片选手必须提供本地肖像。")
    if d["audio"] is not None:
        asset(d["audio"], MEDIA_AUDIO)
    if sum(state[4] for _, _, state in assets.values()) > MAX_INPUT:
        raise ToolError("素材总大小超过 512 MiB，请缩小本次输入。")
    # Reject distinct names pointing to the same path on case-insensitive filesystems.
    if len({name.casefold() for name in assets}) != len(assets):
        raise ToolError("素材路径存在仅大小写不同的名称。")
    return brief_data, assets, d["audio"] is not None, frames


def _stage_brief(path, validated, target, secret, base=None):
    data, assets, _, _ = validated
    target.mkdir()
    with (target / "brief.json").open("xb") as stream:
        stream.write(data)
    for name, (source, limit, state) in assets.items():
        if _checked_path(base or path.parent, name, secret) != source:
            raise ToolError("审核后素材路径发生变化。")
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        _transfer(source, limit, destination, expected=state)
    return target / "brief.json"


def _skill_root(root):
    """Templates ship with the app; a workspace may not contain skills/paper-cut."""
    return root if (root / SKILL / "template").is_dir() else PROJECT_ROOT


def _template(root, secret, demo=False):
    files = {}
    for name in TEMPLATE_NAMES:
        path = _checked_path(root, f"{SKILL}/template/{name}", secret)
        files[f"template/{name}"] = (path, _read(path, 256 * 1024))
    stock = _json(files["template/stock.json"][1])
    stock_names = set()
    for group in stock.values():
        if not isinstance(group, dict):
            raise ToolError("纸层素材清单无效。")
        for row in group.values():
            name = row.get("src") if isinstance(row, dict) else None
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}\.png", name):
                raise ToolError("纸层素材清单包含越界或无效路径。")
            stock_names.add(name)
    if not 1 <= len(stock_names) <= 48:
        raise ToolError("纸层素材清单大小无效。")
    for name in stock_names:
        rel = f"template/stock/{name}"
        path = _checked_path(root, f"{SKILL}/{rel}", secret)
        files[rel] = (path, _transfer(path, 16 * 1024**2))
    if demo:
        name = "examples/make_demo.py"
        path = _checked_path(root, f"{SKILL}/{name}", secret)
        files[name] = (path, _read(path, 64 * 1024))
    return files


def _stage_template(files, target):
    for rel, (source, fingerprint) in files.items():
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(fingerprint, bytes):
            with dest.open("xb") as stream:
                stream.write(fingerprint)
        elif _transfer(source, 16 * 1024**2, dest) != fingerprint:
            raise ToolError("审核后的纸层素材发生变化，未执行模板。")
    return target / "template/build.py"


def _abs_setting(name):
    value = os.environ.get(name)
    if value and len(value) <= 1024 and not any(c in value for c in "\r\n\0"):
        path = Path(value)
        if path.is_absolute():
            return path
    return None


def _first_file(paths, *, executable=False, basename=None):
    for path in paths:
        if path is None:
            continue
        try:
            path = path.resolve(strict=True)
            if (path.is_file() and (not basename or path.name.casefold() == basename)
                    and (not executable or (path.suffix.lower() == ".exe" if os.name == "nt" else os.access(path, os.X_OK)))):
                return path
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def _children(parent, pattern):
    if parent is None:
        return []
    paths = []
    try:
        with os.scandir(parent) as entries:
            for index, entry in enumerate(entries):
                if index >= 1024:
                    break
                if (pattern.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)
                        and not getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400):
                    paths.append(Path(entry.path))
    except OSError:
        pass
    return sorted(paths, key=lambda p: p.name, reverse=True)


def _pinned_cli(package):
    if package is not None:
        try:
            _directory(package)
            _directory(package / "bin")
            manifest = _json(_read(package / "package.json", 64 * 1024))
            bins = manifest.get("bin")
            if (manifest.get("name") == "hyperframes" and manifest.get("version") == VERSION
                    and isinstance(bins, dict) and bins.get("hyperframes") in ("./bin/hyperframes.mjs", "bin/hyperframes.mjs")):
                entry = package / "bin/hyperframes.mjs"
                with _open_file(entry, 64 * 1024):
                    pass
                return entry
        except (OSError, ToolError):
            pass
    return None


def _which(name):
    """A PATH executable, so a real ffmpeg wins over a bundled stub."""
    found = shutil.which(name)
    return Path(found) if found else None


def _resources():
    home = Path.home()
    dsh = home / ".dsh"
    local = _abs_setting("LOCALAPPDATA")
    dependencies = dsh / "dsh-runtimes/dsh-primary-runtime/dependencies"
    runtimes = _children(dsh / "drawai-video-runtime", re.compile(r"v1-[A-Za-z0-9_-]{1,90}"))
    compositors = [p / "node_modules/@remotion/compositor-win32-x64-msvc" for p in runtimes]
    ext = ".exe" if os.name == "nt" else ""
    python = _first_file([_abs_setting("PAPER_CUT_PYTHON"), dependencies / f"python/python{ext}"], executable=True)
    node = _first_file([_abs_setting("PAPER_CUT_NODE"), dependencies / f"node/bin/node{ext}"], executable=True)
    gsap = _first_file([_abs_setting("PAPER_CUT_GSAP"), dsh / "profiles/desktop/node_modules/dsh-hyperframes/skills/talking-head-recut/assets/vendor/gsap.min.js"])
    ffmpeg = _first_file([_abs_setting("PAPER_CUT_FFMPEG"), _abs_setting("HYPERFRAMES_FFMPEG_PATH"),
                          _which(f"ffmpeg{ext}"), *(p / f"ffmpeg{ext}" for p in compositors)], executable=True)
    # The upstream Python template calls the literal command 'ffprobe'.
    ffprobe = _first_file([_abs_setting("PAPER_CUT_FFPROBE"), _abs_setting("HYPERFRAMES_FFPROBE_PATH"),
                           _which(f"ffprobe{ext}"), *(p / f"ffprobe{ext}" for p in compositors)],
                          executable=True, basename=f"ffprobe{ext}")
    cache = local / "npm-cache/_npx" if local else None
    npx = _children(cache, re.compile(r"[0-9a-f]{8,64}"))
    packages = [_abs_setting("PAPER_CUT_HYPERFRAMES_PACKAGE"), *(p / "node_modules/hyperframes" for p in npx)]
    cli = next((entry for package in packages if (entry := _pinned_cli(package)) is not None), None)
    browsers = _children(local / "ms-playwright" if local else None, re.compile(r"chromium(?:_headless_shell)?-\d{2,6}"))
    edge = [p / "Microsoft/Edge/Application/msedge.exe" for name in ("ProgramFiles(x86)", "ProgramFiles")
            if (p := _abs_setting(name)) is not None]
    browser = _first_file([_abs_setting("PAPER_CUT_BROWSER"), _abs_setting("HYPERFRAMES_BROWSER_PATH"),
                           *(p / "chrome-headless-shell-win64/chrome-headless-shell.exe" for p in browsers),
                           *(p / "chrome-win64/chrome.exe" for p in browsers), *edge], executable=True)
    win = _abs_setting("SYSTEMROOT") or _abs_setting("WINDIR")
    fonts = None
    for directory in (_abs_setting("PAPER_FONT_DIR"), win / "Fonts" if win else None):
        if directory and all((directory / name).is_file() for name in FONT_FILES):
            fonts = directory
            break
    return {"python": python, "node": node, "gsap": gsap, "ffmpeg": ffmpeg, "ffprobe": ffprobe,
            "hyperframes_cli": cli, "browser": browser, "fonts": fonts}


def _env(resources, scratch, *, render=False):
    env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR") if name in os.environ}
    runtime_dirs = [resources[k].parent for k in ("ffprobe", "ffmpeg", "node", "python") if resources.get(k)]
    win = _abs_setting("SYSTEMROOT")
    if win:
        runtime_dirs.append(win / "System32")
    env.update({"PATH": os.pathsep.join(str(p) for p in dict.fromkeys(runtime_dirs)), "TMP": str(scratch),
                "TEMP": str(scratch), "TMPDIR": str(scratch), "DO_NOT_TRACK": "1", "CI": "1", "NO_COLOR": "1",
                "NODE_DISABLE_COMPILE_CACHE": "1", "HYPERFRAMES_NO_UPDATE_CHECK": "1",
                "HYPERFRAMES_NO_AUTO_INSTALL": "1", "PUPPETEER_SKIP_DOWNLOAD": "true"})
    if resources.get("fonts"):
        env["PAPER_FONT_DIR"] = str(resources["fonts"])
    if render:
        # Do not consume the user's .hyperframes config or cached authentication state.
        local_home = scratch / "home"
        local_home.mkdir(exist_ok=True)
        env.update({"HOME": str(local_home), "USERPROFILE": str(local_home), "LOCALAPPDATA": str(local_home),
                    "APPDATA": str(local_home), "HYPERFRAMES_BROWSER_PATH": str(resources["browser"]),
                    "HYPERFRAMES_FFMPEG_PATH": str(resources["ffmpeg"]),
                    "HYPERFRAMES_FFPROBE_PATH": str(resources["ffprobe"])})
    return env


def _stage_error(stage, message):
    return _Blocked(f"{stage}：{message}")


def _create_dir(target, timeout=10.0, *, ignore_existing=False):
    """Create one directory, but never wait on the filesystem forever.

    Security software, backup agents or cloud-sync clients can hold a create call
    in a watched folder indefinitely; an unbounded hang looks exactly like a crash
    and leaves the conversation stuck with no error.
    """
    target = Path(target)
    outcome = {}

    def create():
        try:
            os.mkdir(target)
            outcome["ok"] = True
        except FileExistsError as exc:
            outcome["exists"] = exc
        except OSError as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=create, name="paper-cut-mkdir", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        log.warning("在 %s 创建目录超过 %s 秒未返回，已停止等待", target.parent, timeout)
        raise _Blocked(f"创建目录 {target} 超过 {timeout:g} 秒没有返回：系统调用被挂住了，"
                       "常见原因是安全软件、备份或云同步在拦截该目录的写入。把该目录（或整个工作区）"
                       "加入排除项，或把工作区换到别的本地磁盘后重试。")
    if "error" in outcome:
        log.warning("创建目录 %s 失败：%s", target, outcome["error"])
        raise _Blocked(f"无法创建目录 {target}：{outcome['error']}")
    if "exists" in outcome and not ignore_existing:
        raise _Blocked(f"目录已存在，不会合并或覆盖：{target}")
    return target


def _scratch_dir(root, prefix, timeout=10.0):
    target = Path(root) / f"{prefix}{uuid.uuid4().hex[:12]}"
    _create_dir(target, timeout)
    log.info("临时目录已创建：%s", target.name)
    return target


def _remove_tree(path, timeout=30.0):
    """Remove scratch output without letting a stuck delete block the turn."""
    def remove():
        shutil.rmtree(path, ignore_errors=True)

    worker = threading.Thread(target=remove, name="paper-cut-cleanup", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        log.warning("临时目录 %s 未能在 %s 秒内删除，已留下：%s", path.name, timeout, path)


@contextmanager
def _scratch(root, prefix):
    target = _scratch_dir(root, prefix)
    try:
        yield target
    finally:
        _remove_tree(target)


def _scratch_base():
    """Scratch copies live in the OS temp folder, not next to the user's assets.

    A workspace can forbid directory creation (security software, sync clients),
    which would otherwise block preflight before it even reads the template.
    """
    return Path(tempfile.gettempdir())


def _stop(process):
    if os.name == "nt":
        win = _abs_setting("SYSTEMROOT")
        taskkill = win / "System32/taskkill.exe" if win else None
        if taskkill and taskkill.is_file() and process.poll() is None:
            try:
                subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                               cwd=str(taskkill.parent), env={"SYSTEMROOT": str(win)}, shell=False,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=5, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=5)


def _run(stage, argv, cwd, env, scratch, secret):
    """Time/output limits and bounded reads from a regular temporary log, not pipes."""
    log.info("阶段 %s 启动：%s（上限 %ss，cwd %s）", stage, Path(str(argv[0])).name,
             LIMITS[stage], Path(str(cwd)).name)
    started = time.monotonic()
    try:
        with tempfile.TemporaryFile(mode="w+b", dir=scratch) as capture:
            proc = subprocess.Popen([str(arg) for arg in argv], cwd=str(cwd), env=env, shell=False,
                                    stdin=subprocess.DEVNULL, stdout=capture, stderr=subprocess.STDOUT,
                                    start_new_session=os.name != "nt")
            deadline = time.monotonic() + LIMITS[stage]
            try:
                while proc.poll() is None:
                    if os.fstat(capture.fileno()).st_size > MAX_LOG:
                        raise _stage_error(stage, "日志超出上限，已请求停止进程。")
                    if time.monotonic() >= deadline:
                        raise _stage_error(stage, "超过时间上限，已请求停止进程。")
                    try:
                        proc.wait(timeout=min(.05, max(.001, deadline - time.monotonic())))
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if proc.poll() is None:
                    log.warning("阶段 %s 被强制停止（已运行 %.1f 秒）", stage, time.monotonic() - started)
                    _stop(proc)
            capture.seek(0)
            data = capture.read(MAX_LOG + 1)
        if len(data) > MAX_LOG:
            raise _stage_error(stage, "日志超出上限，结果未采用。")
        if proc.returncode:
            text = clean_output(data.decode("utf-8", errors="replace"), secret, MAX_LOG).strip()
            log.warning("阶段 %s 退出码 %s，用时 %.1f 秒：%s", stage, proc.returncode,
                        time.monotonic() - started, text[-300:].replace("\n", " ⏎ "))
            raise _stage_error(stage, f"退出码 {proc.returncode}。" + (f"\n{text[-900:]}" if text else ""))
        log.info("阶段 %s 完成，用时 %.1f 秒，输出 %d 字节", stage, time.monotonic() - started, len(data))
        return data
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("阶段 %s 无法启动或结束：%s", stage, exc)
        raise _stage_error(stage, "当前环境无法启动或结束固定进程；未确认成功。") from None


def _python(resources, script, args):
    return [resources["python"], "-I", "-B", "-X", "utf8", "-c", PYTHON_ENTRY, script.parent, script, *args]


def _artifact_tree(project):
    result, count, total = {}, 0, 0
    pending = [_directory(project)]
    while pending:
        parent = pending.pop()
        for path in parent.iterdir():
            count += 1
            if count > MAX_FILES:
                raise ToolError("工程文件数量超出上限。")
            rel = path.relative_to(project).as_posix()
            if rel == "paper-cut.mp4":
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){0,5}", rel):
                raise ToolError("工程包含不支持的文件路径。")
            _safe_path(project, rel)
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                pending.append(_directory(path))
                continue
            total += info.st_size
            if total > MAX_PROJECT:
                raise ToolError("工程文件总大小超过上限。")
            size, digest = _transfer(path, MAX_FILE)
            result[rel] = [size, digest]
    return result


def _write_json(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=True, separators=(",", ":"))


def _png(path, width, height):
    with _open_file(path, MAX_FILE) as (stream, _):
        header = stream.read(24)
    if (len(header) != 24 or header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            or struct.unpack(">II", header[16:]) != (width, height)):
        raise _Blocked("封面文件不存在或尺寸不符，未确认构建成功。")


def _build_record(project, frames, synthetic):
    _png(project / "cover.png", 2560, 1440)
    _png(project / "cover-thumb.png", 320, 180)
    qa = _json(_read(project / "qa-plan.json", MAX_BRIEF))
    if qa.get("fps") != 30 or type(qa.get("frames")) is not int or qa["frames"] != frames or not qa.get("motion"):
        raise _Blocked("几何验证的帧数或结果不符合构建清单。")
    manifest = _artifact_tree(project)
    if not {"index.html", "event.js", "assets/layers.js", "assets/provenance.json", "qa-plan.json",
            "cover.png", "cover-thumb.png", "hyperframes.json", "verify.cjs"} <= manifest.keys():
        raise _Blocked("构建缺少必需工程文件。")
    return {"schema": 1, "job_id": project.parent.name, "synthetic": synthetic, "frames": frames, "manifest": manifest}


def _signed_record(path, record, secret, kind, *, create_key=True):
    key = secret.encode("utf-8") if secret else _local_key(path.parents[1], create=create_key)
    payload = json.dumps(record, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    return {"record": record, "mac": hmac.new(key, b"paper-cut/v1/" + kind + b"\0" + payload, "sha256").hexdigest()}


def _local_key(base, *, create):
    # Standalone callers with no app secret share this key only within their own local workspace.
    # Hidden from generic model-facing file tools; not a security boundary against the OS user.
    key_path = base / ".paper-cut-signing-key"
    if create and not os.path.lexists(key_path):
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(key_path, flags, 0o600), "wb") as stream:
                stream.write(os.urandom(32))
        except FileExistsError:
            pass
    key = _read(key_path, 32)
    if len(key) != 32:
        raise _Blocked("本地任务密钥不可用，不能核实任务来源。")
    return key


def _load_record(path, limit, secret, kind):
    saved = _json(_read(path, limit))
    record, mac = saved.get("record"), saved.get("mac")
    if not isinstance(record, dict) or not isinstance(mac, str) or not re.fullmatch(r"[0-9a-f]{64}", mac):
        raise _Blocked("任务记录未通过来源核验。")
    if not secret and not os.path.lexists(path.parents[1] / ".paper-cut-signing-key"):
        raise _Blocked("缺少本地任务密钥；任务来源未核实。")
    if not hmac.compare_digest(mac, _signed_record(path, record, secret, kind, create_key=False)["mac"]):
        raise _Blocked("任务记录未通过来源核验。")
    return record


def _job_bases(root):
    """Job folders live in the workspace, but the app folder is an allowed fallback.

    A workspace can refuse directory creation (security software, sync clients,
    read-only media), and the tool still has to finish; the project then lives in
    the app's own outputs/paper-cut and only the final video is copied out.
    """
    bases = [Path(root) / JOBS]
    app = PROJECT_ROOT / JOBS
    if app not in bases:
        bases.append(app)
    return bases


def _job_base(root, job_id):
    for base_root in (Path(root), PROJECT_ROOT):
        candidate = base_root / JOBS / job_id
        if candidate.is_dir():
            return candidate
    return None


def _job(root, job_id, secret):
    located = None
    for base_root in (Path(root), PROJECT_ROOT):
        try:
            located = _directory(_checked_path(base_root, f"{JOBS}/{job_id}", secret))
        except ToolError:
            continue
        break
    if located is None:
        raise _Blocked("找不到该任务的工程记录；请先用 build 构建。")
    base = located
    project = _directory(_checked_path(base, "project", secret))
    record = _load_record(_checked_path(base, "built.json", secret), MAX_BRIEF, secret, b"build")
    if (record.get("schema") != 1 or record.get("job_id") != job_id or type(record.get("synthetic")) is not bool
            or type(record.get("frames")) is not int or not 1 <= record["frames"] <= MAX_FRAMES
            or not isinstance(record.get("manifest"), dict)):
        raise _Blocked("任务没有本工具完成构建的记录。")
    if _artifact_tree(project) != record["manifest"]:
        raise _Blocked("工程已改变；不能当作已审核工程使用。请重新构建并查看封面。")
    if not {"index.html", "cover.png", "cover-thumb.png", "qa-plan.json"} <= record["manifest"].keys():
        raise _Blocked("任务记录缺少固定交付物。")
    return base, project, record


def _present(action, status, record, probe=None, base=None, root=None):
    base = base if base is not None else (_job_base(root, record["job_id"]) if root is not None else None)
    project = base / "project" if base is not None else None
    prefix = None
    if project is not None and root is not None:
        try:
            prefix = project.relative_to(Path(root)).as_posix()
        except ValueError:
            prefix = str(project)
    elif project is not None:
        prefix = str(project)
    prefix = prefix or f"{JOBS}/{record['job_id']}/project"
    result = {"action": action, "status": status, "job_id": record["job_id"], "synthetic": record["synthetic"],
              "frames": record["frames"], "fps": 30, "project_path": prefix, "cover_path": f"{prefix}/cover.png",
              "cover_thumb_path": f"{prefix}/cover-thumb.png", "qa_plan_path": f"{prefix}/qa-plan.json"}
    if probe is None:
        result["message"] = ("已通过 Node 几何核验；未导出视频。请先查看工程和封面，再单独批准渲染。"
                             if status == "built" else "工程及封面仍保留；本次未确认视频交付。")
    else:
        result.update(mp4_path=f"{prefix}/paper-cut.mp4", **probe,
                      message="已通过 HyperFrames check、严格渲染与 ffprobe 技术规格核验；未声称已目视审片或试听。")
    return result


def _approval(action, target, approve, secret):
    if contains_secret(str(target), secret):
        raise ToolError("审批路径疑似含凭据，未执行。")
    effect = {
        "preflight": "调用工作区 paper-cut Python 模板预检真实清单；不创建工程，临时副本会清理。",
        "build": "调用本地 paper-cut Python 模板与 Node 几何校验；创建新工程及封面，不渲染视频。",
        "demo": "运行指定 paper-cut 合成样例生成器、模板和 Node 几何校验；新工程只含虚构素材，不渲染视频。",
        "render": "请仅在已经查看此任务工程和封面后批准。调用已安装 HyperFrames 0.8.194 检查及严格渲染，再用 ffprobe 核验；不覆盖现有成片。",
    }[action]
    return callable(approve) and approve(Approval(f"paper_cut_{action}", str(target), effect + NOTICE)) is True


def _output_dir(root):
    path = root
    for name in JOBS.split("/"):
        path /= name
        _create_dir(path, ignore_existing=True)
        _directory(path)
    return path


def _probe(video, frames, resources, env, scratch, secret):
    with _open_file(video, MAX_VIDEO):
        pass
    info = _json(_run("ffprobe", [resources["ffprobe"], "-v", "error", "-select_streams", "v:0", "-count_frames",
                                "-show_entries", "stream=width,height,avg_frame_rate,nb_read_frames:format=format_name",
                                "-of", "json", video], video.parent, env, scratch, secret))
    try:
        stream, = info["streams"]
        valid = (stream["width"] == 1920 and stream["height"] == 1080
                 and Fraction(stream["avg_frame_rate"]) == 30 and int(stream["nb_read_frames"]) == frames
                 and "mp4" in info["format"]["format_name"].split(","))
    except (TypeError, ValueError, IndexError, KeyError, ZeroDivisionError, AttributeError):
        valid = False
    if not valid:
        raise _Blocked("ffprobe 未确认 1920×1080、30fps 和预期解码帧数；不交付该文件。")
    return {"width": 1920, "height": 1080}


def _existing_video(base, project, record, secret):
    video, marker = project / "paper-cut.mp4", base / "rendered.json"
    if not os.path.lexists(video) and not os.path.lexists(marker):
        return None
    if not os.path.lexists(video) or not os.path.lexists(marker):
        raise _Blocked("存在成片路径或未完成的核验记录；不会覆盖，也不把该文件报告为已验证。")
    report = _load_record(marker, 16 * 1024, secret, b"render")
    size, digest = _transfer(video, MAX_VIDEO)
    if report != {"job_id": record["job_id"], "frames": record["frames"], "release": VERSION,
                  "width": 1920, "height": 1080, "size": size, "sha256": digest}:
        raise _Blocked("成片与 ffprobe 核验记录不符，不能作为已验证视频交付。")
    return {"width": 1920, "height": 1080}


def _missing(action, resources, *, audio=False):
    keys = {"preflight": ("python",), "build": ("python", "node", "gsap", "fonts"),
            "demo": ("python", "node", "gsap", "fonts"),
            "render": ("node", "ffmpeg", "ffprobe", "hyperframes_cli", "browser")}[action]
    if audio and "ffprobe" not in keys:
        keys += ("ffprobe",)
    return [key for key in keys if not resources[key]]


def _delivery_dir(root, value, secret):
    """Validate (not create) a workspace-relative directory for a delivered video."""
    if not isinstance(value, str) or not 1 <= len(value) <= 420 or "\\" in value:
        raise ToolError("输出目录必须是工作区相对路径，使用 / 分隔。")
    parts = value.strip("/").split("/")
    if any(part in {"", ".", ".."} or part != part.strip() for part in parts):
        raise ToolError("输出目录包含不受支持的路径片段。")
    target = root.joinpath(*parts)
    try:
        target = target.resolve()
    except OSError:
        raise ToolError("输出目录无法解析。") from None
    if target != root and root not in target.parents:
        raise ToolError("输出目录必须位于工作区内。")
    if target.exists() and not target.is_dir():
        raise ToolError("输出目标已存在且不是目录。")
    return target


def run_paper_cut(action, *, brief=None, job_id=None, output=None, assets=None, approve=None,
                  secret="", root=PROJECT_ROOT):
    """Expose one allowlisted paper-cut stage; don't accept any arbitrary commands or paths."""
    if not isinstance(action, str) or action not in ACTIONS:
        raise ToolError("此操作不在 paper-cut 白名单内。")
    if action in {"preflight", "build"}:
        if job_id is not None or not isinstance(brief, str) or len(brief) > 420 or "\\" in brief:
            raise ToolError("此操作只接受 工作区相对路径/.../brief.json。")
        parts = brief.split("/")
        if len(parts) < 2 or parts[-1] != "brief.json" or any(part in {"", ".", ".."} for part in parts):
            raise ToolError("真实输入须为工作区内 .../brief.json，素材放在同一目录；不会以演示素材替代。")
    elif brief is not None:
        raise ToolError("此操作不接受 brief。")
    if output is not None and action != "render":
        raise ToolError("只有 render 接受输出目录。")
    if assets is not None and action not in {"preflight", "build"}:
        raise ToolError("只有 preflight/build 接受素材目录。")
    if action == "render" or job_id is not None:
        if action not in {"status", "render"} or not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            raise ToolError("只接受本工具返回的 32 位小写十六进制 job_id。")
    root = Path(root).resolve(strict=True)
    skill_root = _skill_root(root)
    asset_base = _checked_path(root, assets, secret) if assets else None
    if asset_base is not None:
        _directory(asset_base)
    record = None
    log.info("paper-cut %s 开始：brief=%s assets=%s root=%s", action, brief, assets, root)
    try:
        if job_id is not None:
            base, project, record = _job(root, job_id, secret)
            probe = _existing_video(base, project, record, secret)
            if action == "status":
                return _present(action, "rendered" if probe else "built", record, probe, root=root)
            if probe:
                existing = _present(action, "rendered", record, probe, root=root)
                existing["message"] = "该任务已有已验证成片，本次未重新运行或覆盖。"
                if output:
                    delivery = _delivery_dir(root, output, secret)
                    if os.path.lexists(delivery / "paper-cut.mp4"):
                        raise _Blocked("输出目录已有 paper-cut.mp4，未覆盖。")
                    delivery.mkdir(parents=True, exist_ok=True)
                    _directory(delivery)
                    _transfer(project / "paper-cut.mp4", MAX_VIDEO, delivery / "paper-cut.mp4")
                    existing["delivered"] = str((delivery / "paper-cut.mp4").relative_to(root)).replace("\\", "/")
                return existing
        if action == "status":
            resources = _resources()
            try:
                _template(skill_root, secret, demo=True)
                template_ok = True
            except (OSError, ToolError):
                template_ok = False
            missing = {stage: (["paper_cut_template"] if stage != "render" and not template_ok else [])
                              + _missing(stage, resources) for stage in ACTIONS[1:]}
            return {"action": action, "status": "blocked" if any(missing.values()) else "ready",
                    "missing": missing, "pinned_hyperframes": VERSION,
                    "message": "只检查安装路径及模板文件；未运行程序、未安装依赖。" + NOTICE}
        resources = _resources()
        if action == "render":
            missing = _missing(action, resources)
            if missing:
                raise _Blocked("缺少本地渲染依赖：" + ", ".join(missing) + "；未下载安装。")
            if not _approval(action, project, approve, secret):
                return {"action": action, "status": "denied", "message": "未获得本次渲染确认；没有执行。"}
            delivery = _delivery_dir(root, output, secret) if output else None
            if delivery is not None and os.path.lexists(delivery / "paper-cut.mp4"):
                raise _Blocked("输出目录已有 paper-cut.mp4，未渲染也未覆盖；请换目录。")
            checked = _job(root, job_id, secret)
            if checked != (base, project, record) or _resources() != resources:
                raise _Blocked("审批后工程或运行时配置发生变化，未渲染。")
            if _existing_video(base, project, record, secret):
                raise _Blocked("审批期间出现成片，未覆盖。")
            # Fixed CLI runs in a fresh exact copy. This avoids overwriting existing project
            # files even if two render approvals race, and confines CLI side products.
            with tempfile.TemporaryDirectory(prefix="render-", dir=base) as work:
                scratch = Path(work)
                runner = scratch / "project"
                runner.mkdir()
                for rel, fingerprint in record["manifest"].items():
                    source = _checked_path(project, rel, secret)
                    target = runner / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if list(_transfer(source, MAX_FILE, target)) != fingerprint:
                        raise _Blocked("复制时工程发生变化，未渲染。")
                env = _env(resources, scratch, render=True)
                cli = [resources["node"], resources["hyperframes_cli"]]
                _run("check", cli + ["check", "."], runner, env, scratch, secret)
                candidate = runner / "paper-cut.mp4"
                if os.path.lexists(candidate):
                    raise _Blocked("渲染目标已存在，未覆盖。")
                _run("render", cli + list(RENDER_ARGS), runner, env, scratch, secret)
                probe = _probe(candidate, record["frames"], resources, env, scratch, secret)
                if _job(root, job_id, secret) != (base, project, record):
                    raise _Blocked("渲染期间工程发生变化，未发布成片。")
                if _existing_video(base, project, record, secret):
                    raise _Blocked("另一进程已交付成片，未覆盖。")
                size, digest = _transfer(candidate, MAX_VIDEO, project / "paper-cut.mp4")
                marker = base / "rendered.json"
                report = {"job_id": job_id, "frames": record["frames"], "release": VERSION,
                          "size": size, "sha256": digest, **probe}
                _write_json(marker, _signed_record(marker, report, secret, b"render"))
            result = _present(action, "rendered", record, probe, base=base, root=root)
            if delivery is not None:
                delivery.mkdir(parents=True, exist_ok=True)
                _directory(delivery)
                _transfer(project / "paper-cut.mp4", MAX_VIDEO, delivery / "paper-cut.mp4")
                result["delivered"] = str((delivery / "paper-cut.mp4").relative_to(root)).replace("\\", "/")
                result["message"] = f"成片已验证并复制到 {result['delivered']}；未覆盖任何已有文件。"
            return result
        synthetic = action == "demo"
        templates = _template(skill_root, secret, demo=synthetic)
        log.debug("模板已校验（%d 个文件）", len(templates))
        if synthetic:
            source = templates["examples/make_demo.py"][0]
            validated = None
        else:
            source = _checked_path(root, brief, secret)
            validated = _brief_inputs(source, secret, asset_base)
            log.info("清单已校验：%d 个素材已确认，预计 %d 帧（30fps 约 %.1f 秒）",
                     len(validated[1]), validated[3], validated[3] / 30)
        missing = _missing(action, resources, audio=validated is not None and validated[2])
        if missing:
            raise _Blocked("缺少本地依赖：" + ", ".join(missing) + "；未下载安装。")
        log.info("依赖检查通过，等待用户确认 %s", action)
        if not _approval(action, source, approve, secret):
            return {"action": action, "status": "denied", "message": "未获得本次用户确认；没有执行。"}
        log.info("已获得确认，复核输入与运行时")
        if (_template(skill_root, secret, demo=synthetic) != templates or _resources() != resources
                or (validated is not None and (_checked_path(root, brief, secret) != source
                                               or _brief_inputs(source, secret, asset_base) != validated))):
            raise _Blocked("审批后输入、模板或运行时配置发生变化，未执行。")
        log.info("复核通过，开始执行 %s", action)
        if action == "preflight":
            with _scratch(_scratch_base(), "paper-cut-preflight-") as scratch:
                script = _stage_template(templates, scratch / "skill")
                staged = _stage_brief(source, validated, scratch / "input", secret, asset_base)
                log.info("素材已复制 %d 个，开始运行模板预检（预计帧数 %d）", len(validated[1]), validated[3])
                data = _run("preflight", _python(resources, script, [staged, scratch / "project", "--preflight"]),
                            scratch, _env(resources, scratch), scratch, secret)
                summary = re.fullmatch(rb"Preflight OK: (\d+) rendered players, (\d+) shots, (\d+) frames; no output written\.\s*", data)
                if not summary or int(summary[3]) != validated[3] or (scratch / "project").exists():
                    raise _Blocked("预检未产生符合模板约定的结果。")
            return {"action": action, "status": "preflight_ok", "brief": brief, "synthetic": False,
                    "players": int(summary[1]), "shots": int(summary[2]), "frames": int(summary[3]), "fps": 30,
                    "message": "基础输入与数据预检通过；没有构建或导出视频。"}
        try:
            base = _output_dir(root) / uuid.uuid4().hex
            _create_dir(base)
        except _Blocked as exc:
            log.warning("工作区无法创建 %s 下的工程目录（%s），改用应用目录存放", JOBS, exc)
            base = _output_dir(PROJECT_ROOT) / uuid.uuid4().hex
            _create_dir(base)
        project = base / "project"
        with _scratch(base, "build-") as scratch:
            script = _stage_template(templates, scratch / "skill")
            env = _env(resources, scratch)
            if synthetic:
                generator = scratch / "skill/examples/make_demo.py"
                _run("demo_input", _python(resources, generator, [scratch / "input"]), scratch, env, scratch, secret)
                staged = _checked_path(scratch, "input/brief.json", secret)
                validated = _brief_inputs(staged, secret)
                if validated[2]:
                    raise _Blocked("合成样例意外包含音轨，未继续构建。")
            else:
                staged = _stage_brief(source, validated, scratch / "input", secret, asset_base)
            gsap = scratch / "gsap.min.js"
            _stage_resource(resources["gsap"], gsap, 512 * 1024)
            _run("build", _python(resources, script, [staged, project, "--gsap", gsap]), scratch, env, scratch, secret)
            _directory(_checked_path(base, "project", secret))
            verifier = _checked_path(project, "verify.cjs", secret)
            for name in ("verify.cjs", "radar-paper.js", "choreography.js"):
                if _read(_checked_path(project, name, secret), 256 * 1024) != templates[f"template/{name}"][1]:
                    raise _Blocked("工程中的几何校验脚本不符合已批准模板。")
            for name, variable in (("event.js", "PAPER_EVENT"), ("assets/layers.js", "DRGPaperArt")):
                raw = _read(_checked_path(project, name, secret), MAX_BRIEF).rstrip(b"\r\n")
                prefix = f"window.{variable}=".encode()
                if not raw.startswith(prefix) or not raw.endswith(b";"):
                    raise _Blocked("工程中的几何数据不符合模板约定。")
                _json(raw[len(prefix):-1])
            _artifact_tree(project)  # Reject links before Node reads the generated assets.
            _run("geometry", [resources["node"], verifier], project, env, scratch, secret)
            completed = _build_record(project, validated[3], synthetic)
            marker = base / "built.json"
            _write_json(marker, _signed_record(marker, completed, secret, b"build"))
        return _present(action, "built", completed, base=base, root=root)
    except _Blocked as exc:
        result = _present(action, "blocked", record, root=root) if record is not None else {"action": action, "status": "blocked"}
        result["message"] = clean_output(str(exc), secret)
        log.info("paper-cut %s 未执行：%s", action, result["message"])
        return result
    except (OSError, ToolError) as exc:
        result = _present(action, "blocked", record, root=root) if record is not None else {"action": action, "status": "blocked"}
        if isinstance(exc, ToolError):
            result["message"] = clean_output(str(exc), secret)
            log.warning("paper-cut %s 参数或输入无效：%s", action, result["message"])
        else:
            result["message"] = "所需文件缺失、已存在或当前环境无权访问；未确认完成，不会覆盖现有文件。"
            # The safe message hides which os call failed; the log keeps the details.
            log.exception("paper-cut %s 遇到系统错误：%s", action, exc)
        return result
