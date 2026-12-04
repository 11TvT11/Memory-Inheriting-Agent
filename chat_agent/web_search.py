"""Search public web snippets through DeepSeek; never fetch result pages."""

import ipaddress
import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

if __package__:
    from .safe_tools import ToolError, clean_output, contains_secret, terminal_text
else:
    from safe_tools import ToolError, clean_output, contains_secret, terminal_text

SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
MAX_QUERY = 128
DEFAULT_COUNT = 4
MAX_COUNT = 5
MAX_OUTPUT = 1200
MAX_RESPONSE_BYTES = 128 * 1024
TIMEOUT = 10

WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "搜索公开网页，返回标题、链接和简短摘要，不打开网页。仅提交公开检索词，不传私人网址、本地路径或凭据。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY},
                "count": {"type": "integer", "minimum": 1, "maximum": MAX_COUNT, "default": DEFAULT_COUNT},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}

# Remove public URLs before checking for path-like fragments of the query.
_URL_TOKEN = re.compile(r"(?:[a-z][a-z0-9+.-]*:|(?<![\w:/]))//[^\s<>\"'`“”‘’。，、；！？]*", re.I)
_AUTHORITY = re.compile(r"(?:\[[0-9a-f:.]+\]|[^\[\]:]+)(?::[0-9]+)?", re.I)
_LOCAL_PATH = re.compile(
    r"\bfile:\s*|(?<!\w)[a-z]:(?=[/\\]|[^\W\d_])"
    r"|(?<![\w:/])(?:~|\.{1,2})?[/\\][^\s/\\]"
    r"|[\w.-]+[/\\][\w.-]+"
    r"|(?<![\w.])(?:\.env(?:\.[\w-]+)?|id_(?:rsa|ed25519)|[\w.-]+\."
    r"(?:txt|csv|tsv|md|json|ya?ml|toml|ini|log|pdf|docx?|xlsx?|pptx?|pem|key|pfx|html?|py|ps1|exe))(?=$|[^\w.-])",
    re.I,
)
_BARE_LOCAL = re.compile(
    r"(?<![\w.-])(?:localhost|[a-z0-9-]+\.(?:localhost|local|localdomain|internal|lan|home|corp|test|invalid|onion)|[a-z0-9-]+\.home\.arpa)(?![\w.-])",
    re.I,
)
_BARE_IPV4 = re.compile(r"(?<![\w.])(?:[0-9]+\.){3}[0-9]+(?!\w|\.[\w.])")
_BARE_IPV6 = re.compile(r"(?<![\w:])(?=[0-9a-f:]*:[0-9a-f:]*:)[0-9a-f:.]+(?![\w:])", re.I)
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.I)
_PRIVATE_SUFFIXES = {"localhost", "local", "localdomain", "internal", "lan", "home", "corp", "test", "invalid", "onion"}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _public_ip(address):
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _public_ip(address.ipv4_mapped)
        if address.is_site_local:
            return False
    return address.is_global and not (address.is_multicast or address.is_reserved)


def _public_url(value):
    if not value or value != terminal_text(value) or any(char.isspace() or char in '\\<>"`' for char in value):
        return False
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (parsed.scheme not in {"http", "https"} or not host or "@" in parsed.netloc
                or "%" in parsed.netloc or not _AUTHORITY.fullmatch(parsed.netloc) or parsed.port == 0):
            return False
        if host.endswith("."):
            host = host[:-1]
        if parsed.netloc.startswith("[") and ":" not in host:
            return False
        try:
            return _public_ip(ipaddress.ip_address(host))
        except ValueError:
            if ":" in host or parsed.netloc.startswith("["):
                return False
        dns = host.encode("idna").decode("ascii").lower()
        labels = dns.split(".")
        tld = labels[-1]
        return (len(labels) >= 2 and len(dns) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in labels)
                and tld not in _PRIVATE_SUFFIXES and re.search(r"[a-z]", tld) is not None
                and not re.fullmatch(r"0x[0-9a-f]+", tld)
                and not (tld == "arpa" and labels[-2] == "home"))
    except (ValueError, UnicodeError):
        return False


def _text_forms(text):
    # Test URL-escaped material as well as the literal contents.
    yield text
    for _ in range(2):
        decoded = unquote(text)
        if decoded == text:
            break
        yield decoded
        text = decoded


def _check_query(query, secret):
    if not isinstance(query, str) or not 1 <= len(query) <= MAX_QUERY or query != terminal_text(query):
        raise ToolError("搜索词必须是 1–128 字符的公开文本。")
    query = query.strip()
    if not query or any(c in query for c in "\n\t"):
        raise ToolError("搜索词须为非空单行公开文本。")

    def mask_public_url(match):
        url = match.group().rstrip(".,;!?)]}")
        if not _public_url(url):
            raise ToolError("搜索不接受私人网址、凭据链接或文件路径。")
        return " "

    for form in _text_forms(query):
        if contains_secret(form, secret):
            raise ToolError("搜索词疑似包含凭据，未发送。")
        remaining = _URL_TOKEN.sub(mask_public_url, form)
        if _LOCAL_PATH.search(remaining) or _BARE_LOCAL.search(remaining):
            raise ToolError("搜索不接受本地路径或私人网址。")
        for pattern in (_BARE_IPV4, _BARE_IPV6):
            for match in pattern.finditer(remaining):
                try:
                    address = ipaddress.ip_address(match.group().rstrip("."))
                except ValueError:
                    continue
                if not _public_ip(address):
                    raise ToolError("搜索不接受私人 IP 地址。")
    return query


def _output_text(value, secret, limit):
    if not isinstance(value, str):
        return ""
    if any(contains_secret(form, secret) for form in list(_text_forms(value))[1:]):
        return "[已隐藏凭据]"
    text = clean_output(value, secret=secret, max_chars=limit)
    return " ".join(text.split())


def _fit(value, budget):
    # Count JSON escapes too, but never truncate a link into a different URL.
    while len(json.dumps(value, ensure_ascii=False)) - 2 > budget:
        value = value[:-1]
    return value


def _format_results(data, count, secret):
    items = data.get("results") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ToolError("搜索服务返回了无法识别的结果。")
    result = {"results": []}
    budget = MAX_OUTPUT - len(json.dumps(result, ensure_ascii=False))
    excerpts = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if (not isinstance(url, str) or len(url) > MAX_OUTPUT or url in seen or not _public_url(url)
                or any(contains_secret(form, secret) for form in _text_forms(url))
                or clean_output(url, secret=secret, max_chars=MAX_OUTPUT) != url):
            continue
        row = {"title": "", "url": url, "snippet": ""}
        size = len(json.dumps(row, ensure_ascii=False)) + (2 if excerpts else 0)
        if size > budget:
            continue
        budget -= size
        seen.add(url)
        result["results"].append(row)
        excerpts.append((item.get("title"), item.get("snippet")))
        if len(excerpts) == count:
            break
    for i, (row, (title, snippet)) in enumerate(zip(result["results"], excerpts)):
        share = budget // (len(excerpts) - i)
        for name, text, limit in (("title", title, 84), ("snippet", snippet, 240)):
            value = _fit(_output_text(text, secret, limit), share)
            size = len(json.dumps(value, ensure_ascii=False)) - 2
            row[name] = value
            share -= size
            budget -= size
    return result


def web_search(api_key, query, count=DEFAULT_COUNT):
    """Return a short result dict or raise ToolError without raw service details."""
    if not isinstance(api_key, str) or not re.fullmatch(r"[!-~]{1,1024}", api_key):
        raise ToolError("搜索需要有效的 DeepSeek API 密钥。")
    if type(count) is not int or not 1 <= count <= MAX_COUNT:
        raise ToolError("搜索结果数量必须是 1–5 的整数。")
    query = _check_query(query, api_key)
    body = json.dumps({"query": query, "count": count}, ensure_ascii=False).encode("utf-8")
    request = Request(SEARCH_URL, data=body, method="POST", headers={
        "Authorization": "Bearer " + api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    try:
        with build_opener(_NoRedirect()).open(request, timeout=TIMEOUT) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ToolError("搜索服务响应超过大小限制。")
        data = json.loads(raw.decode("utf-8"))
    except HTTPError as exc:
        status = exc.code
        exc.close()
        if status in (401, 403):
            raise ToolError("DeepSeek 未授权此次搜索。") from None
        if status == 429:
            raise ToolError("DeepSeek 搜索请求达到频率限制，请稍后重试。") from None
        if 300 <= status < 400:
            raise ToolError("搜索服务尝试重定向，请求已停止。") from None
        raise ToolError("DeepSeek 搜索服务未能完成请求。") from None
    except (OSError, HTTPException):
        raise ToolError("无法连接 DeepSeek 搜索服务或请求超时。") from None
    except (ValueError, RecursionError):
        raise ToolError("搜索服务返回了无法读取的响应。") from None
    return _format_results(data, count, api_key)
