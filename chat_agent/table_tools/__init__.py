"""定义公开赛事表格的 DeepSeek 工具参数，并限制提取范围。"""

import csv
import json
import re
import stat
from pathlib import Path, PureWindowsPath
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from .vlr import parse_stats
from .calculations import statistics

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VLR_PATH = re.compile(r"/event/stats/([0-9]+)(?:/[a-zA-Z0-9_-]+)?/?")
HAOJIAO_PATH = re.compile(r"/wiki/tour/[a-zA-Z0-9_-]+/([a-zA-Z0-9_-]+)/?")
SAVED_URL = re.compile(r"<!--\s*saved from url=\(\d+\)\s*(https://[^\s<>]+)\s*-->", re.IGNORECASE)
MAX_HTML_BYTES = 4 * 1024 * 1024
MAX_RESULT_CHARS = 16000
TABLE_TOOL = {
    "type": "function",
    "function": {
        "name": "extract_web_table",
        "description": (
            "从用户提供的在线网址或本地 HTML 中提取赛事表格，返回列名、实际行数、预览和当前会话工作区内的 CSV 相对路径。文件保存后已读回核对，预览截断不影响导出。"
            "支持 VLR.gg 赛事统计和号角赛事详情。使用 url 或 html_file；本地 HTML 不需要原网址。"
            "如果用户给的是文件路径，只传 html_file，原样传递整个路径，不要猜测或补填网址。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "在线提取时传完整的 HTTPS 赛事网址，保留查询参数。"},
                "html_file": {
                    "type": "string",
                    "description": "用户当前消息中明确指定的本地 .html/.htm 绝对路径，或项目 imports/ 下的文件名。支持中文和空格，不需要 url。",
                },
                "section": {
                    "type": "string", "enum": ["auto", "players", "standings"],
                    "description": "默认 auto；players 是选手数据，standings 是赛事积分榜（仅号角）。",
                },
                "preview_rows": {
                    "type": "integer", "minimum": 1, "maximum": 100,
                    "description": "要返回给模型查看的最大数据行数（默认 12）；CSV 始终保留提取到的全部行。",
                },
            },
            "additionalProperties": False,
        },
    },
}


class TableError(Exception):
    """可以安全告知用户的表格提取错误。"""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _parse_url(url):
    if not isinstance(url, str) or len(url) > 2048 or any(char.isspace() for char in url):
        raise TableError("请传入完整的 HTTPS 赛事网址。")
    try:
        parts = urlsplit(url)
        host = parts.netloc.lower()
    except ValueError:
        raise TableError("赛事网址格式无效。") from None
    if parts.scheme != "https":
        raise TableError("只支持 HTTPS 赛事网址。")
    if host in {"vlr.gg", "www.vlr.gg"}:
        match = VLR_PATH.fullmatch(parts.path)
        if match:
            return "vlr", match[1], urlunsplit(("https", "www.vlr.gg", parts.path, parts.query, ""))
    if host == "web.haojiao.cc":
        match = HAOJIAO_PATH.fullmatch(parts.path)
        if match:
            return "haojiao", match[1], url
    raise TableError("仅支持 VLR.gg 的 /event/stats/ 赛事统计页和号角的 /wiki/tour/ 赛事详情页。")


def _read_html(url):
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
    try:
        with build_opener(_NoRedirect).open(request, timeout=20) as response:
            data = response.read(MAX_HTML_BYTES + 1)
            encoding = response.headers.get_content_charset() or "utf-8"
    except HTTPError as exc:
        exc.close()
        raise TableError(f"目标网站未返回表格页面（HTTP {exc.code}）。") from None
    except OSError:
        raise TableError("无法连接目标网站或请求超时。") from None
    if len(data) > MAX_HTML_BYTES:
        raise TableError("目标网页过大，未提取表格。")
    try:
        return data.decode(encoding, errors="replace")
    except LookupError:
        raise TableError("目标网页的文本编码无法识别。") from None


def _read_saved_html(filename):
    if not isinstance(filename, str) or not 1 <= len(filename) <= 2048 or any(ord(char) < 32 for char in filename):
        raise TableError("请指定本地 .html 或 .htm 文件的绝对路径，或 imports/ 中的文件名。")
    path = Path(filename)
    windows_path = PureWindowsPath(filename)
    if path.suffix.lower() not in (".html", ".htm"):
        raise TableError("本地文件须为 .html 或 .htm 格式。")
    if (
        filename.startswith(("//", "\\\\")) or windows_path.is_reserved()
        or any(part in (".", "..") or ":" in part for part in windows_path.parts if part != windows_path.anchor)
        or (windows_path.drive and not windows_path.is_absolute())
    ):
        raise TableError("不支持网络路径、设备路径或带路径跳转的 HTML 文件路径。")
    imports = PROJECT_ROOT / "imports"
    local_absolute = path.is_absolute()
    if not local_absolute:
        if "/" in filename or "\\" in filename:
            raise TableError("请使用完整绝对路径，或只提供 imports/ 中的文件名。")
        path = imports / path
    try:
        target = path.resolve(strict=True)
        if (
            (not local_absolute and target.parent != imports)
            or not target.is_file()
            or str(target).startswith(("//", "\\\\"))
            or target.suffix.lower() not in (".html", ".htm")
        ):
            raise TableError("只能读取本地的普通 HTML 文件。")
        with target.open("rb") as file:
            data = file.read(MAX_HTML_BYTES + 1)
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, PermissionError):
            raise TableError("当前环境无权读取这个 HTML 文件。请在本机终端运行，或将文件复制到项目 imports/。") from None
        raise TableError("无法找到或读取这个 HTML 文件，请检查你提供的路径。") from None
    if len(data) > MAX_HTML_BYTES:
        raise TableError("本地 HTML 文件超过 4 MB，未提取表格。")
    try:
        return data.decode("utf-8-sig")
    except UnicodeError:
        raise TableError("请以 UTF-8 编码保存本地 HTML 文件。") from None


def _parse_saved_table(html, section):
    from .haojiao import parse_tournament_html

    # 根据页面标记识别表格。浏览器可选的来源注释仅用于标明出处，
    # 不会向其中的网址发起请求。
    kind, headers, rows = parse_tournament_html(html, section)
    site = "haojiao"
    if not rows and section != "standings":
        kind, (headers, rows) = "players", parse_stats(html)
        site = "vlr"
    if not headers or not rows:
        raise TableError("未能从本地 HTML 解析所请求的表格。可能没有数据行、指定的表格类型不匹配，或文件中的表格结构尚未适配。")

    event_id, source_url = "local", None
    source = SAVED_URL.search(html[:8192])
    if source:
        try:
            saved_site, saved_id, saved_url = _parse_url(source[1])
        except TableError:
            pass
        else:
            if saved_site == site:
                event_id = saved_id
                source_url = urlunsplit((*urlsplit(saved_url)[:3], "", ""))
    return site, event_id, source_url, kind, headers, rows


def _spreadsheet_cell(value):
    # 保留 -1.2 等数值的原始形式，禁止导出可执行公式。
    candidate = value.lstrip()
    if candidate.startswith(("=", "+", "-", "@")) and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?", candidate):
        return "'" + value
    return value


def extract_web_table(url=None, section="auto", preview_rows=12, html_file=None, *, task="", workspace=None):
    if (url is None) == (html_file is None):
        raise TableError("请提供赛事网址或本地 HTML 文件，两者任选其一。")
    if section not in ("auto", "players", "standings"):
        raise TableError("表格类型应为 auto、players 或 standings。")
    if type(preview_rows) is not int or not 1 <= preview_rows <= 100:
        raise TableError("preview_rows 必须是 1 到 100 的整数。")

    if html_file is not None:
        source = "saved_html"
        site, event_id, source_url, kind, headers, rows = _parse_saved_table(_read_saved_html(html_file), section)
    else:
        site, event_id, source_url = _parse_url(url)
        if site == "vlr" and section == "standings":
            raise TableError("VLR.gg 赛事统计页提供选手数据，不提供赛事积分榜。")
        source = "http_html"
        html = _read_html(source_url)
        if site == "vlr":
            kind, (headers, rows) = "players", parse_stats(html)
        else:
            from .haojiao import parse_tournament_html, read_tournament

            kind, headers, rows = parse_tournament_html(html, section)
            if not rows:
                try:
                    kind, headers, rows = read_tournament(source_url, section)
                except TableError as exc:
                    raise TableError(
                        f"HTTP 已取得网页源码，但源码不含所请求的表格。{exc}"
                        "如果已在浏览器中看到表格，可保存渲染后的 HTML，再在聊天里提供本地文件路径。"
                    ) from None
                source = "browser"
    if not headers or not rows:
        raise TableError("页面没有可提取的数据行，可能尚无数据或网页结构已变更。")

    filename = Path("exports") / f"{site}-{event_id}-{kind}-{uuid4().hex[:8]}.csv"
    try:
        # 目录由宿主选定，拒绝符号链接和 Windows 联接点，不回退到另一个目录。
        root = Path(workspace if workspace is not None else PROJECT_ROOT).resolve(strict=True)
        target = root / filename
        target.parent.mkdir(exist_ok=True)
        info = target.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise TableError("工作区 exports 必须是普通目录。")
        # 同一个独占句柄写入并逐行回读，比较经过公式转义的内容。
        with target.open("x+", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file)
            writer.writerow(map(_spreadsheet_cell, headers))
            writer.writerows([_spreadsheet_cell(cell) for cell in row] for row in rows)
            file.seek(0)
            reader = csv.reader(file)
            for row in [headers, *rows]:
                if next(reader, None) != [_spreadsheet_cell(cell) for cell in row]:
                    raise TableError("CSV 回读与提取内容不一致，无法确认导出。")
            if next(reader, None) is not None:
                raise TableError("CSV 回读行数不一致，无法确认导出。")
    except (OSError, csv.Error, RuntimeError):
        raise TableError("提取到了表格，但无法在当前工作区 exports 目录保存并核对 CSV。") from None

    # 全表仍在内存中时统计，避免从截断的预览推断全表排名。
    stats = statistics(headers, rows, task)
    preview = []
    remaining = MAX_RESULT_CHARS
    for row in rows[:preview_rows]:
        length = len(json.dumps(row, ensure_ascii=False))
        if length > remaining:
            break
        preview.append(row)
        remaining -= length
    return {
        "source_url": source_url,
        "source": source,
        "section": kind,
        "columns": headers,
        "rows": preview,
        "row_count": len(rows),
        "preview_truncated": len(preview) < len(rows),
        **({"full_table_stats": stats} if stats else {}),
        "csv_path": filename.as_posix(),
        "csv_verified": True,
    }
