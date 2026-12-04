"""Read recent entries from Haojiao's rendered, public match calendar."""

import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

if __package__:
    from .safe_tools import ToolError, clean_output
    from .web_fetch import fetch_public_markdown
else:
    from safe_tools import ToolError, clean_output
    from web_fetch import fetch_public_markdown

HOME = "https://web.haojiao.cc/"
BEIJING = timezone(timedelta(hours=8))
MAX_ROWS = 12
DAY = re.compile(r"(?m)^(\d{4})[./-](\d{1,2})[./-](\d{1,2})(?:今天|昨天|明天|星期[一二三四五六日天]|周[一二三四五六日天])?\s*$")
KICKOFF = re.compile(r"(?m)^((?:[01]\d|2[0-3]):[0-5]\d)(倒计时[^\n]*|已结束|未开始|进行中|直播中|已取消)?$")
SERIES = re.compile(r"\(BO[1-9]\)", re.I)

HAOJIAO_SCHEDULE_TOOL = {"type": "function", "function": {
    "name": "read_haojiao_schedule",
    "description": "读号角公开比赛日历中指定近期日期的无畏契约未完赛条目。用在 web_search 搜号角后；首页是日历，不是选手统计页。返回页面显示时间和覆盖范围；未标时区不要猜。",
    "parameters": {"type": "object", "properties": {
        "days": {"type": "integer", "minimum": 1, "maximum": 7, "default": 5},
    }, "required": [], "additionalProperties": False},
}}


def _today():
    return datetime.now(BEIJING).date()


def _schedule_rows(body, day, secret):
    items = list(KICKOFF.finditer(body))
    rows = []
    for i, header in enumerate(items):
        if header[2] in {"已结束", "已取消"}:
            continue
        tail = body[header.end():items[i + 1].start() if i + 1 < len(items) else len(body)]
        lines = [line.strip() for line in tail.splitlines() if line.strip()]
        if len(lines) < 6 or not SERIES.fullmatch(lines[0]) or lines[2] != "VS":
            continue
        if lines[4] not in {"未开始", "进行中", "直播中"}:
            continue
        rows.append({"date": day.isoformat(), "time": header[1], "teams": [clean_output(lines[1], secret, 35),
                     clean_output(lines[3], secret, 35)], "event": clean_output(lines[5], secret, 85),
                     "status": lines[4], "format": lines[0][1:-1]})
    return rows


def read_haojiao_schedule(api_key, days=5):
    if type(days) is not int or not 1 <= days <= 7:
        raise ToolError("赛程天数须为 1–7 的整数。")
    today = _today()
    requested = [today + timedelta(days=i) for i in range(days)]
    _, content = fetch_public_markdown(api_key, HOME)
    start = content.find("比赛日历")
    if start < 0:
        raise ToolError("未在号角首页读到比赛日历，无法核实该来源。")
    calendar = content[start:].partition("到底了，本周暂无更多比赛")[0]
    headings = list(DAY.finditer(calendar))
    matches, covered = [], []
    for i, heading in enumerate(headings):
        try:
            day = date(*(int(part) for part in heading.groups()))
        except ValueError:
            continue
        if day not in requested or day.isoformat() in covered:
            continue
        body = calendar[heading.end():headings[i + 1].start() if i + 1 < len(headings) else len(calendar)]
        rows = _schedule_rows(body, day, api_key)
        if rows:
            covered.append(day.isoformat())
            matches.extend(rows)
    if not matches:
        raise ToolError("读到了号角日历，但未能核实所请求日期的未完赛条目；这不代表没有比赛。")
    if len(matches) > MAX_ROWS:
        # Round-robin across days. Actual source row counts remain visible.
        buckets = {day: [row for row in matches if row["date"] == day] for day in covered}
        for bucket in buckets.values():
            bucket.sort(key=lambda row: "待定" in row["teams"])
        selected = [bucket[i] for i in range(max(map(len, buckets.values()))) for bucket in buckets.values() if i < len(bucket)][:MAX_ROWS]
    else:
        selected = matches
    return {"source": "号角", "source_url": HOME, "timezone": "号角页面显示时间（未明确标注时区）",
            "covered_dates": sorted(covered), "unverified_dates": [day.isoformat() for day in requested if day.isoformat() not in covered],
            "matched_count": len(matches), "partial": len(matches) > MAX_ROWS or len(covered) != days,
            "note": "仅为本次核实的未完赛条目；待定对阵按原样，赛程可能变动。",
            "matches": sorted(selected, key=lambda row: (row["date"], row["time"]))}
