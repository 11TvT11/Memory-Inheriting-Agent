"""Compact, display-safe summaries of tool activity for the chat transcript.

The web UI shows one collapsed line per batch of tool calls. Everything here is
derived from the model's call arguments and from the short error text of a
result: full tool output (file contents, table rows, page bodies) never leaves
this module, so expanding the panel cannot leak a result the transcript would
not otherwise show.
"""

import json
import re

MAX_ITEMS = 40
MAX_TARGET = 120
MAX_DETAIL = 160

VERBS = {
    "read_local_file": "读取文件",
    "read_local_skill": "读取技能",
    "list_local_skills": "查看技能",
    "run_cli": "执行命令",
    "edit_code": "修改文件",
    "run_project_tests": "运行测试",
    "web_search": "搜索网页",
    "read_web_page": "读取网页",
    "extract_web_table": "提取表格",
    "read_haojiao_schedule": "查询赛程",
    "read_schedule": "查询赛程",
    "run_paper_cut": "制作视频",
    "copy_external_readonly": "复制文件",
    "save_session_goal": "更新计划",
}
FALLBACK_VERB = "调用工具"

# The first present key becomes the line's locator, so the collapsed summary is
# still checkable ("修改文件 · 2-1/2026/晋升赛/brief.json") without expanding it.
TARGET_KEYS = {
    "read_local_file": ("path",),
    "read_local_skill": ("name",),
    "run_cli": ("path", "action"),
    "edit_code": ("path",),
    "web_search": ("query",),
    "read_web_page": ("url",),
    "extract_web_table": ("html_file", "url"),
    "read_haojiao_schedule": ("days",),
    "read_schedule": ("start_on",),
    "run_paper_cut": ("brief", "job_id", "output"),
    "copy_external_readonly": ("source",),
    "save_session_goal": ("goal",),
}
PAPER_CUT_VERBS = {
    "preflight": "预检视频",
    "build": "构建视频",
    "render": "渲染视频",
    "demo": "制作示例",
    "status": "检查视频",
}

_WHITESPACE = re.compile(r"[\r\n\t\x0b\x0c]+")


def _clean(value, limit):
    text = _WHITESPACE.sub(" ", str(value)).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _arguments(function):
    raw = function.get("arguments") if isinstance(function, dict) else None
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def describe(call, result=None):
    """Describe one call as a small dict; malformed model output degrades quietly."""
    function = call.get("function") if isinstance(call, dict) else None
    name = function.get("name") if isinstance(function, dict) else None
    name = name if isinstance(name, str) else ""
    args = _arguments(function)
    verb = VERBS.get(name, FALLBACK_VERB)
    if name == "run_paper_cut":
        action = args.get("action")
        verb = PAPER_CUT_VERBS.get(action, verb) if isinstance(action, str) else verb
    target = ""
    for key in TARGET_KEYS.get(name, ()):
        value = args.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            continue
        target = _clean(value, MAX_TARGET)
        if target:
            break
    status, detail = "ok", ""
    if isinstance(result, dict):
        error = result.get("error")
        if isinstance(error, str) and error.strip():
            status, detail = "error", _clean(error, MAX_DETAIL)
        elif result.get("status") == "denied":
            message = result.get("message")
            status = "skipped"
            detail = _clean(message if isinstance(message, str) and message.strip() else "未获得确认，没有执行。",
                            MAX_DETAIL)
    return {"name": name, "verb": verb, "target": target, "status": status, "detail": detail}


def summary(items):
    """Return the collapsed line, e.g. 已读取文件，执行命令，修改文件等."""
    verbs = []
    for item in items:
        verb = item.get("verb") if isinstance(item, dict) else None
        if isinstance(verb, str) and verb and verb not in verbs:
            verbs.append(verb)
    if not verbs:
        return ""
    return "已" + "，".join(verbs) + ("等" if len(verbs) >= 3 else "")


def _result(content):
    if not isinstance(content, str):
        return None
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def collect(messages):
    """Recover the stored activity of one saved turn, in call order."""
    results = {}
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if isinstance(call_id, str):
                results[call_id] = _result(message.get("content"))
    items = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if len(items) >= MAX_ITEMS:
                return items
            call_id = call.get("id") if isinstance(call, dict) else None
            items.append(describe(call, results.get(call_id)))
    return items
