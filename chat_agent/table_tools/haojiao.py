"""Extract tables visible in the dynamically rendered Haojiao tournament page."""

import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from . import TableError

ROOT = "#tour_detail_page"
BROWSER_HOSTS = {"web.haojiao.cc", "api.haojiao.cc", "files.haojiao.cc"}
TAB_NAMES = {"players": "数据", "standings": "排名"}
PLAYER_MARKER = f"{ROOT} table tbody tr:not(.ant-table-measure-row):not(.ant-table-placeholder) > td:visible"
STANDINGS_MARKER = f"{ROOT} ._1rjkV, {ROOT} ._1H5Tt"


def _text(node):
    return " ".join(node.get_text(" ", strip=True).split())


def parse_players(html):
    soup = BeautifulSoup(html, "html.parser")
    # Ant Design may put the header and the scrollable body in separate tables.
    for container in soup.select(f"{ROOT} .ant-table, {ROOT} table"):
        columns = [_text(cell) for cell in container.select("thead tr > th:not(.ant-table-cell-scrollbar)")]
        if "选手" not in columns or "ACS" not in columns:
            continue
        rows = []
        for row in container.select("tbody tr:not(.ant-table-measure-row):not(.ant-table-placeholder)"):
            cells = [cell for cell in row.find_all("td", recursive=False) if "ant-table-cell-scrollbar" not in cell.get("class", [])]
            if len(cells) != len(columns):
                continue
            values = [_text(cell) for cell in cells]
            if "特工" in columns:
                index = columns.index("特工")
                icons = []
                for image in cells[index].select("img"):
                    path = urlsplit(image.get("src", "")).path
                    stem = PurePosixPath(path).stem
                    label = image.get("alt") or image.get("title")
                    if not label and re.fullmatch(r"[a-zA-Z][a-zA-Z_-]{1,24}", stem):
                        label = stem
                    if label:
                        icons.append(label)
                values[index] = "; ".join(icons + ([values[index]] if values[index] else []))
            rows.append(values)
        if rows:
            return columns, rows
    return [], []


def parse_standings(html):
    soup = BeautifulSoup(html, "html.parser")
    for header, row, cell in (
        ("._2LZdT", "._1rjkV", ".srZSa"),
        ("._2_1Fu", "._1H5Tt", "._2f_ma"),
    ):
        tables = []
        for head in soup.select(f"{ROOT} {header}"):
            body = head.find_next_sibling()
            if not body:
                continue
            # The standings widget uses divs, with a group label and a toggle column.
            headings = [_text(item) for item in head.select(f":scope > {cell}")]
            if not headings:
                headings = [_text(item) for item in head.find_all(["div", "span"], recursive=False)]
            if not headings:
                continue
            group = headings[0]
            indexes = [index for index, heading in enumerate(headings) if index == 0 or heading]
            columns = ["队伍"]
            for index in indexes[1:]:
                name = headings[index]
                if name == "∑":
                    name = {"地图": "地图净胜", "回合": "回合净胜"}.get(columns[-1], "积分")
                columns.append(name)
            rows = []
            for item in body.select(row):
                values = [_text(value) for value in item.select(f":scope > {cell}")]
                if len(values) == len(headings) and values[0]:
                    rows.append([values[index] for index in indexes])
            if rows:
                tables.append((group, columns, rows))
        if len(tables) == 1 and tables[0][0] in ("", "队伍"):
            return tables[0][1:]
        if tables:
            columns = list(dict.fromkeys(column for _, headings, _ in tables for column in headings))
            rows = []
            for index, (label, headings, values) in enumerate(tables, start=1):
                mapping = {name: pos for pos, name in enumerate(headings)}
                group = label if label and label != "队伍" else f"表 {index}"
                rows.extend([group] + [row[mapping[name]] if name in mapping else "" for name in columns] for row in values)
            return ["分组"] + columns, rows
    return [], []


def parse_tournament_html(html, section):
    """Return the requested table from HTML without running scripts or making requests."""
    choices = ("players", "standings") if section == "auto" else (section,)
    for kind in choices:
        parser = parse_players if kind == "players" else parse_standings
        columns, rows = parser(html)
        if rows:
            return kind, columns, rows
    return section, [], []


def _allow_request(route):
    url = urlsplit(route.request.url)
    if url.scheme == "https" and url.netloc.lower() in BROWSER_HOSTS:
        route.continue_()
    else:
        route.abort()


def read_tournament(url, section):
    try:
        from playwright.sync_api import Error, TimeoutError, sync_playwright
    except ImportError:
        raise TableError("号角页面需要浏览器渲染。请安装 README 所列的浏览器依赖。") from None

    denied = []

    def watch(response):
        if response.status in (401, 403) and urlsplit(response.url).hostname in {
            "api.haojiao.cc", "web.haojiao.cc",
        } and (response.request.resource_type == "document" or "/wiki/api/" in response.url):
            denied.append(response.status)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True, chromium_sandbox=True, timeout=12000)
            try:
                context = browser.new_context(locale="zh-CN", viewport={"width": 1440, "height": 900}, service_workers="block", accept_downloads=False)
                context.route("**/*", _allow_request)
                page = context.new_page()
                page.on("response", watch)
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
                choices = ("players", "standings") if section == "auto" else (section,)
                for kind in choices:
                    tab = page.locator(ROOT).get_by_text(TAB_NAMES[kind], exact=True).first
                    try:
                        tab.click(timeout=6500)
                        page.locator(PLAYER_MARKER if kind == "players" else STANDINGS_MARKER).first.wait_for(
                            state="visible", timeout=6500,
                        )
                    except TimeoutError:
                        continue
                    parser = parse_players if kind == "players" else parse_standings
                    columns, rows = parser(page.content())
                    if rows:
                        return kind, columns, rows
            finally:
                browser.close()
    except OSError:
        raise TableError("当前环境无法启动 Edge 渲染号角页面。请在本机 PowerShell 中运行项目，并确认已安装 Microsoft Edge。") from None
    except Error as exc:
        if denied:
            raise TableError(f"号角网站拒绝加载赛事数据（HTTP {denied[-1]}），未读取到表格。") from None
        if "launch" in str(exc).lower() or "executable" in str(exc).lower():
            raise TableError("无法启动 Edge 渲染号角页面，请确认已安装 Microsoft Edge 且运行环境允许启动浏览器。") from None
        raise TableError("无法加载号角赛事页面，请检查站点可访问性后重试。") from None
    if denied:
        raise TableError(f"号角网站拒绝加载赛事数据（HTTP {denied[-1]}），未读取到表格。")
    raise TableError("号角页面没有显示所请求的表格，可能没有可用数据或页面布局已变更。")
