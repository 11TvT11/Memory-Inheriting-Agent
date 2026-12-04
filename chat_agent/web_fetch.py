"""Read an excerpt of a public web page via DeepSeek's hosted Fetch API."""

import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request, build_opener

if __package__:
    from .safe_tools import ToolError, clean_output, contains_secret
    from .web_search import _NoRedirect, _public_url, _text_forms
else:
    from safe_tools import ToolError, clean_output, contains_secret
    from web_search import _NoRedirect, _public_url, _text_forms

FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"
MAX_RESPONSE_BYTES = 512 * 1024
MAX_EXCERPT = 2200
SENSITIVE_QUERY = re.compile(r"(?:^|[_-])(?:key|auth|password|secret|sig|signature|token|session|credential)(?:$|[_-])|^(?:x-amz-|x-goog-)", re.I)

FETCH_TOOL = {"type": "function", "function": {
    "name": "read_web_page",
    "description": "打开用户给出的或搜索发现的公开网页，返回正文片段。核对赛程、报道或文档时优先用正文，不把搜索摘要当作已核实。可能无法读取登录后或动态加载的内容。",
    "parameters": {"type": "object", "properties": {
        "url": {"type": "string", "description": "公开 HTTP(S) 链接，不带登录信息、凭据或签名"},
        "offset": {"type": "integer", "description": "从这个正文字符位置继续阅读，默认 0", "minimum": 0},
    }, "required": ["url"], "additionalProperties": False},
}}


def fetch_public_markdown(api_key, url):
    if (not isinstance(url, str) or len(url) > 2048 or not _public_url(url)
            or any(contains_secret(form, api_key) for form in _text_forms(url))):
        raise ToolError("只接受不含凭据的公开网页链接。")
    if any(SENSITIVE_QUERY.search(name) for name, _ in parse_qsl(urlsplit(url).query)):
        raise ToolError("链接疑似含认证或签名参数，未打开。")
    req = Request(FETCH_URL, data=json.dumps({"url": url}).encode("utf-8"),
                  headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST")
    req.add_unredirected_header("Authorization", "Bearer " + api_key)
    try:
        with build_opener(_NoRedirect()).open(req, timeout=15) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ToolError("网页读取结果超过大小限制。")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise ValueError
    except HTTPError as exc:
        status = exc.code
        exc.close()
        raise ToolError(f"DeepSeek 网页读取未成功（HTTP {status}），不能据此确认页面内容。") from None
    except (OSError, HTTPException):
        raise ToolError("网页读取请求失败或超时。") from None
    except (ValueError, RecursionError):
        raise ToolError("网页读取服务返回的数据无法识别。") from None
    content = clean_output(data["content"], api_key, MAX_RESPONSE_BYTES)
    title = data.get("title")
    return clean_output(title, api_key, 120) if isinstance(title, str) else "", content


def read_web_page(api_key, url, offset=0):
    if type(offset) is not int or not 0 <= offset < MAX_RESPONSE_BYTES:
        raise ToolError("正文起始位置无效。")
    title, content = fetch_public_markdown(api_key, url)
    end = min(offset + MAX_EXCERPT, len(content))
    return {"requested_url": url, "title": title,
            "status": "read" if content.strip() else "no_readable_content", "excerpt": content[offset:end],
            "next_offset": end if end < len(content) else None}
