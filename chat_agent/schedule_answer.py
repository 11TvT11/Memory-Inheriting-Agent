"""Assemble a supplemental schedule from the archived tool results, not model prose."""

import json
import re

DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
TIME = re.compile(r"[0-9]{2}:[0-9]{2}")
VLR_START = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}:[0-9]{2})(?:[+-][0-9]{2}:[0-9]{2})?")
PRIMARY = "read_haojiao_schedule"
SUPPLEMENT = "read_schedule"
HAOJIAO_SOURCE = "https://web.haojiao.cc/"
VLR_SOURCE = "https://www.vlr.gg/matches"


def _evidence(turn):
    """Read the sequence of schedule calls paired with their own tool results."""
    calls = {}
    for message in turn:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict) and isinstance(call.get("function"), dict) and isinstance(call.get("id"), str):
                    calls[call["id"]] = call["function"].get("name")
        if message.get("role") == "tool" and isinstance(message.get("tool_call_id"), str):
            name = calls.get(message["tool_call_id"])
            content = message.get("content")
            if name not in (PRIMARY, SUPPLEMENT) or not isinstance(content, str):
                continue
            try:
                data = json.loads(content)
            except (ValueError, RecursionError):
                continue
            if isinstance(data, dict):
                yield name, data


def _line(text):
    return " ".join(text.split()) if isinstance(text, str) else ""


def _rows(data, primary):
    if not isinstance(data.get("matches"), list):
        return
    for row in data["matches"]:
        if not isinstance(row, dict):
            continue
        if primary:
            day, time = _line(row.get("date")), _line(row.get("time"))
            if not DAY.fullmatch(day) or not TIME.fullmatch(time):
                continue
        else:
            kickoff = VLR_START.fullmatch(_line(row.get("start")))
            if not kickoff:
                continue
            day, time = kickoff.groups()
        teams = row.get("teams")
        if not isinstance(teams, list) or len(teams) != 2 or not all(_line(team) for team in teams):
            continue
        event = _line(row.get("event"))
        yield day, time, _line(teams[0]), _line(teams[1]), event, _line(row.get("format"))


def _section(title, url, timezone, rows):
    lines = [title, f"来源：{url} · {timezone}"]
    for day, time, left, right, event, series in sorted(set(rows)):
        details = " · ".join(part for part in (event, series) if part)
        lines.append(f"- {day} {time}  {left} vs {right}" + (f"｜{details}" if details else ""))
    return lines


def supplemental_schedule_answer(turn):
    """Return a stable source-separated answer for Haojiao then VLR supplementation.

    Ordinary answers, a single source, and source comparisons not filling a gap
    remain model-written. All evidence comes from this turn, never its summary.
    """
    primary_rows, supplemental_rows, missing = set(), set(), set()
    primary_count = 0
    supplementary_seen = False
    vlr_timezones = set()
    for name, data in _evidence(turn):
        if name == PRIMARY and data.get("source_url") == HAOJIAO_SOURCE:
            primary_rows.update(_rows(data, True))
            dates = data.get("unverified_dates")
            if isinstance(dates, list):
                missing.update(day for day in dates if isinstance(day, str) and DAY.fullmatch(day))
            count = data.get("matched_count")
            if type(count) is int:
                primary_count = max(primary_count, count)
        elif name == SUPPLEMENT and primary_rows and missing:
            if isinstance(data.get("error"), str):
                supplementary_seen = True
            elif data.get("source_url") == VLR_SOURCE and isinstance(data.get("matches"), list):
                supplementary_seen = True
                rows = {row for row in _rows(data, False) if row[0] in missing}
                supplemental_rows.update(rows)
                if rows:
                    vlr_timezones.add(data.get("timezone") == "Asia/Shanghai (UTC+08:00)")
    missing.difference_update(day for day, *_ in primary_rows)
    if not primary_rows or not missing or not supplementary_seen:
        return None

    vlr_rows = {row for row in supplemental_rows if row[0] in missing}
    lines = _section("号角｜已核实的赛程", HAOJIAO_SOURCE, "页面原时间，未标注时区", primary_rows)
    if primary_count > len(primary_rows):
        lines.append(f"以上为本次取得的 {len(primary_rows)} 条预览；号角共匹配到 {primary_count} 条。")
    lines.append("")
    timezone = "北京时间（UTC+8）" if vlr_timezones == {True} else "按来源显示，时区未统一核实"
    if vlr_rows:
        lines.extend(_section("VLR.gg｜仅补查号角未覆盖的日期", VLR_SOURCE, timezone, vlr_rows))
    else:
        lines.extend(["VLR.gg｜补查结果", f"来源：{VLR_SOURCE} · 本次未核实到缺失日期的赛程，不代表没有比赛。"])
    unresolved = sorted(missing - {row[0] for row in vlr_rows})
    if unresolved:
        lines.append("仍未核实的日期：" + "、".join(unresolved) + "。")
    return "\n".join(lines)
