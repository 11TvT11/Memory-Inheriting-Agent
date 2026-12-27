"""处理 DeepSeek 流式传输，并兼容文本形式的工具调用。"""
import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request, urlopen

DEFAULT_MODEL = "deepseek-flash"
API_URL = "https://api.deepseek.com/chat/completions"
# 部分 DeepSeek 部署偶尔会把内部工具调用标记写入普通文本，
# 而没有使用结构化的 tool_calls 字段。解析并恢复这些调用，
# 让本轮对话继续执行，避免向用户显示原始标记。
DSML_HINT = re.compile(r"DSML", re.IGNORECASE)
DSML_TAG = r"<[^<>]*?DSML[^<>]*?>"
DSML_INVOKE = re.compile(
    r"<[^<>]*?DSML[^<>]*?\binvoke\b[^<>]*?name=\"([^\"]+)\"[^<>]*?>(.*?)</[^<>]*?DSML[^<>]*?\binvoke\s*>",
    re.DOTALL | re.IGNORECASE,
)
DSML_PARAM = re.compile(
    r"<[^<>]*?DSML[^<>]*?\bparameter\b[^<>]*?name=\"([^\"]+)\"([^<>]*?)>(.*?)</[^<>]*?DSML[^<>]*?\bparameter\s*>",
    re.DOTALL | re.IGNORECASE,
)
DSML_CALLS = re.compile(
    r"<[^<>]*?DSML[^<>]*?\bcalls\b[^<>]*?>.*?</[^<>]*?DSML[^<>]*?\bcalls\s*>",
    re.DOTALL | re.IGNORECASE,
)
DSML_END = re.compile(r"</[^<>]*?DSML[^<>]*?\b(?:calls|invoke)\s*>", re.IGNORECASE)
DSML_START = re.compile(r"<[^<>]*?DSML", re.IGNORECASE)
TOOL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def parse_dsml_calls(content):
    """解析模型以 DSML 标记写出的工具调用，返回调用列表和剩余文本（calls, remaining_text）。"""
    calls = []
    for index, match in enumerate(DSML_INVOKE.finditer(content)):
        name = match.group(1)
        if not TOOL_NAME.fullmatch(name) or name.startswith("__"):
            continue
        arguments = {}
        for param in DSML_PARAM.finditer(match.group(2)):
            key, attrs, value = param.group(1), param.group(2), param.group(3)
            if not TOOL_NAME.fullmatch(key):
                continue
            if re.search(r"string\s*=\s*\"(?:true|1)\"", attrs, re.IGNORECASE):
                arguments[key] = value
            else:
                try:
                    arguments[key] = json.loads(value)
                except ValueError:
                    arguments[key] = value
        calls.append({"id": f"dsml_{index}", "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}})
    return calls, strip_dsml(content)


def strip_dsml(content):
    """移除 DSML 区块和零散标签，避免在显示或归档的回答中留下标记。"""
    text = DSML_CALLS.sub("", content)
    text = re.sub(DSML_TAG, "", text, flags=re.IGNORECASE)
    return text.strip()


class DsmlStreamFilter:
    """流式输出时过滤 DSML 标记，暂存末尾少量字符以识别跨片段的标记。"""

    HOLD = 12

    def __init__(self):
        self.pending = ""
        self.skipping = False

    def feed(self, chunk):
        self.pending += chunk
        visible = []
        while True:
            if self.skipping:
                end = DSML_END.search(self.pending)
                if end is None:
                    # 保留尚未闭合的结束标签，以便识别跨片段的结束标记。
                    cut = self.pending.rfind("<")
                    self.pending = self.pending[cut:] if cut >= 0 else ""
                    return "".join(visible)
                self.pending = self.pending[end.end():].lstrip()
                self.skipping = False
            start = DSML_START.search(self.pending)
            if start is None:
                keep = self._partial_prefix()
                visible.append(self.pending[:len(self.pending) - keep])
                self.pending = self.pending[len(self.pending) - keep:]
                return "".join(visible)
            visible.append(self.pending[:start.start()])
            self.pending = self.pending[start.start():]
            self.skipping = True

    def flush(self):
        text = "" if self.skipping else self.pending
        self.pending = ""
        return text

    def _partial_prefix(self):
        """暂存以“<”开头且尚未闭合的尾部文本，它可能是 DSML 标签的一部分。"""
        cut = self.pending.rfind("<")
        if cut < 0:
            return 0
        tail = self.pending[cut:]
        return 0 if ">" in tail else len(tail)


class ChatError(Exception):
    """聊天失败时，可在终端安全显示此异常的提示信息。"""


class ContextOverflow(ChatError):
    """服务端明确拒绝了过长的上下文，可在未输出内容时缩短输入后重试。"""


def _sse_data(response):
    """逐条返回 UTF-8 数据事件，无需缓存整个 HTTP 响应。"""
    lines = []
    for raw_line in response:
        line = raw_line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            value = line[5:]
            lines.append(value[1:] if value.startswith(b" ") else value)
        elif not line and lines:
            yield b"\n".join(lines)
            lines.clear()


def _read_completion(response, emit, max_calls):
    content = []
    usage = None
    calls = {}
    finish_reason = None
    for data in _sse_data(response):
        if data == b"[DONE]":
            break
        event = json.loads(data)
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        choices = event.get("choices", [])
        if not choices:  # 部分服务会单独发送仅含用量信息的事件。
            continue
        choice = choices[0]
        delta = choice["delta"]
        chunk = delta.get("content")
        if chunk is not None:
            if not isinstance(chunk, str):
                raise TypeError
            if chunk:
                content.append(chunk)
                emit(chunk)
        for part in delta.get("tool_calls") or []:
            index = part["index"]
            if type(index) is not int or not 0 <= index < max_calls:
                raise ChatError("DeepSeek 返回了无效的工具索引，或工具调用过多。")
            call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            call["id"] += part.get("id") or ""
            if part.get("type") is not None:
                call["type"] = part["type"]
            function = part.get("function") or {}
            for key in ("name", "arguments"):
                call["function"][key] += function.get(key) or ""
        if choice.get("finish_reason") is not None:
            finish_reason = choice["finish_reason"]
    else:
        raise ChatError("DeepSeek 输出中断，未收到完整回复；本轮未保存到对话历史。")

    if finish_reason == "length":
        raise ChatError("DeepSeek 回复达到长度上限，本轮未保存到对话历史。")
    if finish_reason == "content_filter":
        raise ChatError("DeepSeek 回复被内容过滤中止，本轮未保存到对话历史。")
    if finish_reason not in ("stop", "tool_calls"):
        raise ChatError("DeepSeek 未正常完成回复，本轮未保存到对话历史。")
    # 某些部署报告 tool_calls 时实际返回的是 DSML 文本，反过来也可能发生。
    # 此处兼容两种返回形式，文本调用交由后续步骤解析。
    return {
        "content": "".join(content) if content else None,
        "tool_calls": [calls[index] for index in sorted(calls)],
        **({"usage": usage} if usage is not None else {}),
    }


def complete(model, api_key, messages, emit, tools, max_calls, max_tokens=None):
    body = {
        "model": model,
        "messages": messages,
        "thinking": {"type": "disabled"},
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if tools:
        body.update(tools=tools, tool_choice="auto")
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    request = Request(
        API_URL,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        with urlopen(request, timeout=60) as response:
            return _read_completion(response, emit, max_calls)
    except HTTPError as exc:
        status = exc.code
        try:
            detail = exc.read(8192).decode("utf-8", "replace").lower() if status in (400, 413, 422) else ""
        except (OSError, HTTPException):
            detail = ""
        finally:
            exc.close()
        if any(marker in detail for marker in (
            "context_length_exceeded", "maximum context length", "context window exceeded",
            "context length exceeds", "too many input tokens", "上下文长度超限",
        )):
            raise ContextOverflow("模型报告上下文超限。") from None
        hints = {
            401: "请检查 DEEPSEEK_API_KEY 是否正确。",
            402: "请检查 DeepSeek 账户余额。",
            429: "请求过于频繁，请稍后重试。",
        }
        raise ChatError(f"DeepSeek 请求失败（HTTP {status}）。{hints.get(status, '')}") from None
    except (OSError, HTTPException):
        raise ChatError("无法连接 DeepSeek 或响应中断，请检查网络后重试。本轮未保存到对话历史。") from None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise ChatError("DeepSeek 返回了无法识别的响应。") from None


def normalize_reply(message, turn_id, round_index):
    """优先采用原生调用。文本调用的 ID 在重放历史轮次时也必须唯一。"""
    answer = message.get("content")
    calls = message.get("tool_calls")
    if isinstance(answer, str) and DSML_HINT.search(answer):
        parsed, cleaned = parse_dsml_calls(answer)
        if not calls and parsed:
            for index, call in enumerate(parsed):
                call["id"] = f"dsml_{turn_id}_{round_index}_{index}"
            calls = parsed
        answer = cleaned
        if not calls and not answer.strip():
            raise ChatError("DeepSeek 把工具调用写成了无法解析的文本标记；本轮未保存，请重试。")
    return answer, calls
