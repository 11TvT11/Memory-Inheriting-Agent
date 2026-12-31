"""为聊天记录生成简洁、可安全展示的工具活动摘要。

网页端将每批工具调用折叠成一行。
摘要仅从模型的调用参数和工具结果中的简短错误信息生成。
文件内容、表格行、网页正文等完整工具输出
不会通过这个模块传递到界面，
因此展开面板也不会泄露聊天记录之外的结果。
"""

import json
import re

MAX_ITEMS = 40
MAX_TARGET = 120
MAX_DETAIL = 160

VERBS = {
    "parallel_read_tasks": "并行只读调查",
    "send_mail": "发送同伴邮件",
    "load_tool_group": "加载工具分类",
    "search_history": "检索历史证据",
    "read_tool_result": "回查原文",
    "read_local_file": "读取文件",
    "read_local_skill": "读取技能",
    "list_local_skills": "查看技能",
    "run_cli": "执行命令",
    "write_code": "新建代码",
    "edit_code": "修改文件",
    "run_project_tests": "运行测试",
    "web_search": "搜索网页",
    "read_web_page": "读取网页",
    "extract_web_table": "提取表格",
    "read_haojiao_schedule": "查询赛程",
    "read_schedule": "查询赛程",
    "check_roster":"逐人核查选手照片",
    "prepare_radar":"生成雷达视频清单",
    "run_paper_cut": "制作视频",
    "copy_external_readonly": "复制文件",
    "save_session_goal": "更新计划",
}
FALLBACK_VERB = "调用工具"

# 使用第一个有值的字段定位操作对象，
# 方便用户直接核对折叠摘要中的目标，例如“修改文件 · 2-1/2026/晋升赛/brief.json”。
TARGET_KEYS = {
    "read_tool_result": ("result_id",),
    "read_local_file": ("path",),
    "read_local_skill": ("name",),
    "run_cli": ("path", "action"),
    "write_code": ("path",),
    "edit_code": ("path",),
    "web_search": ("query",),
    "read_web_page": ("url",),
    "check_roster":("csv_path",),
    "prepare_radar":("csv_path",),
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
    """用小型字典描述单次调用，遇到格式异常的模型输出时使用默认值。"""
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
        elif name == "run_paper_cut" and result.get("status") == "blocked":
            message = result.get("message")
            status, detail = "error", _clean(message if isinstance(message, str) else "视频操作受阻。", MAX_DETAIL)
        elif result.get("status") == "denied":
            message = result.get("message")
            status = "skipped"
            detail = _clean(message if isinstance(message, str) and message.strip() else "未获得确认，没有执行。",
                            MAX_DETAIL)
    return {"name": name, "verb": verb, "target": target, "status": status, "detail": detail}


def summary(items):
    """生成折叠摘要，例如“已读取文件、执行命令、修改文件等”。"""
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


def add_reference(item, view):
    """网页只显示原文编号和处理方式，不携带摘要正文。"""
    if not isinstance(view, dict) or not isinstance(view.get("mode"), str) or item["status"] != "ok":
        return
    label = {"direct": "直接读取", "extract": "本地提取", "delegate": "子 Agent 摘要", "split": "子 Agent 分片摘要"}.get(view.get("mode"))
    ref = view.get("result_id")
    if label and isinstance(ref, str) and re.fullmatch(r"r[0-9]{1,12}_[0-9a-f]{32}", ref):
        item["detail"] = f"{label} · 原文编号 {ref}"


def collect(messages):
    """按调用顺序还原已保存轮次中的工具活动。"""
    results, views = {}, {}
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if isinstance(call_id, str):
                results[call_id] = _result(message.get("content"))
                if "model_content" in message:
                    views[call_id] = _result(message["model_content"])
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
            item = describe(call, results.get(call_id))
            add_reference(item, views.get(call_id))
            items.append(item)
    return items
