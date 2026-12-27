"""执行层专用证据检索。查询不跨会话或工作区，历史命中不能授予权限。"""
import json
import re
import stat
from time import time
from uuid import uuid4
from pathlib import Path

if __package__:
    from .memory import _local_entry, MemoryError
    from .safe_tools import clean_output, read_local_file, ToolError
else:
    from memory import _local_entry, MemoryError
    from safe_tools import clean_output, read_local_file, ToolError

SEARCH_BYTE_LIMIT = 16 * 1024 * 1024

SEARCH = {"type":"function","function":{"name":"search_history",
    "description":"按字面关键词检索本会话早期问答、任务和工具证据。用短关键词，返回有限片段和原文编号。失效证据须重新读取。",
    "parameters":{"type":"object","properties":{"query":{"type":"string","maxLength":80},
                   "before":{"type":"integer","minimum":1}},"required":["query"],"additionalProperties":False}}}


def initial_query(text):
    """只在执行层预取用户明确引用的检索词，经过与模型调用相同的记录和权限检查。"""
    match = re.search(r'["“「]([^"”」\r\n]{1,80})["”」]',text)
    if match:
        args = json.dumps({"query":match[1]},ensure_ascii=False)
        return {"tool_calls":[dict(id="search_"+uuid4().hex,type="function",
                                   function=dict(name="search_history",arguments=args))]}


def recent_tables(store, question):
    """仅执行层按需恢复表格索引，主会话不保存行内容和工具参数。"""
    if not store.session or not re.search(r"[A-Za-z]{1,10}[-_]?\d{2,16}",question):
        return []
    try:
        store.session.store.open_session(store.session.id)
        if not _local_entry(store.session.raw,stat.S_ISDIR,optional=True):
            return []
        for number in range(store.number-1,max(0,store.number-7),-1):
            path = store.session.raw / f"{number:08}.json"
            info = _local_entry(path,stat.S_ISREG,optional=True)
            if not info or info.st_nlink != 1 or info.st_size>4*1024*1024:
                continue
            items = json.loads(path.read_text(encoding="utf8"))
            for item in reversed(items):
                if item.get("role")!="tool" or item.get("workspace")!=store.workspace:
                    continue
                if item.get("table") and validity(item,store)!="expired":
                    meta = dict(history_only=True,table=True,result_id=item["result_id"])
                    return [dict(role="tool",content=json.dumps(meta))]
    except (OSError,MemoryError,ValueError,KeyError,TypeError,AttributeError,RecursionError):
        pass
    return []
    return None


def archive(records, task_id, number, workspace):
    """合并独立执行轨迹时重新编号，避免不同子任务生成相同调用编号。"""
    calls, refs, result = {}, [], []
    for item in records:
        if item.get("tool_calls"):
            batch = []
            for call in item["tool_calls"]:
                key = task_id + "_" + str(len(calls))
                calls[call["id"]] = (key,call["function"])
                batch.append(dict(call,id=key))
            result.append(dict(item,tool_calls=batch,task_id=task_id))
        elif item.get("role") == "tool":
            key, fn = calls[item["tool_call_id"]]
            if not isinstance(fn,dict) or not isinstance(fn.get("name"),str):
                fn = {"name":"invalid"}
            ref = item.get("result_id") or f"r{number}_{uuid4().hex}"
            entry = dict(item,tool_call_id=key,result_id=ref,task_id=task_id,workspace=workspace)
            entry["observed_at"] = int(time())
            if fn["name"] == "extract_web_table":
                entry["table"] = True
            if fn["name"] in {"read_web_page","web_search","read_schedule","read_haojiao_schedule","extract_web_table"}:
                entry["source"] = {"kind":"remote","expires":entry["observed_at"]+3600}
            if fn["name"] in {"read_tool_result","search_history"}:
                entry["source"] = {"kind":"derived"}
            if fn["name"] == "read_local_skill":
                entry["source"] = {"kind":"derived"}
            if fn["name"] == "read_local_file":
                try:
                    args = json.loads(fn["arguments"])
                    entry["source"] = dict(kind="file",path=args["path"],start=args.get("start_line",1),
                                           count=args.get("line_count",40))
                except (KeyError,TypeError,ValueError):
                    pass
            refs.append(ref)
            result.append(entry)
    return result,refs


def validity(item, store):
    """依据安全读取接口复核同一文件片段，文件删除、权限变化或内容变化时失效。"""
    source = item.get("source")
    if not source:
        return "historical"
    if source.get("kind") == "remote":
        return "expired" if time() >= source["expires"] else "historical"
    if source.get("kind") == "derived":
        return "derived"
    if source.get("kind") == "file":
        try:
            old = json.loads(item["content"])
            now = read_local_file(source["path"],source["start"],source["count"],
                                  root=Path(store.workspace),secret=store.secret)
            return "current" if old == now else "stale"
        except (KeyError,ValueError,ToolError,OSError,TypeError):
            return "stale"
    return "historical"


def lookup(store, ref, result, previous=()):
    if "error" in result or not isinstance(ref,str):
        return result
    try:
        record = next((item for item in previous if item.get("result_id")==ref),None)
        if not record:
            record = store._lookup(ref, int(ref.split("_")[0][1:]))
        if record and record.get("workspace") == store.workspace:
            status = validity(record,store)
            if status == "stale":
                return {"result_id":ref,"error":"历史文件证据已失效，须重新读取当前文件。"}
            if status in ("expired","derived"):
                return dict(result,validity=status,warning="仅作历史线索，当前事实必须重新核验。")
    except (OSError, ValueError, MemoryError, KeyError, TypeError, AttributeError):
        return {"error":"证据不可用。"}
    return result


def search(store, args, previous):
    query = args.get("query")
    before = args.get("before", store.number)
    if (set(args)-{"query","before"} or not isinstance(query,str) or not query.strip() or len(query)>80
            or type(before) is not int or not 1 <= before <= store.number):
        return {"error":"请提供 1 至 80 字的检索词和有效轮次。"}
    hits = []
    def scan(number, items):
        for item in items:
            if item.get("role") == "tool":
                if item.get("workspace") != store.workspace or not item.get("result_id"):
                    continue
            elif item.get("role") not in ("assistant","user") or item.get("tool_calls"):
                continue
            text = item.get("content") or ""
            if query not in text:
                continue
            text = clean_output(text, store.secret, max(4096,len(text)*2))
            pos = text.find(query)
            if pos < 0:
                continue
            state = validity(item,store)
            if state == "derived":
                continue
            hits.append(dict(turn=number,role=item["role"],result_id=item.get("result_id"),validity=state,
                             excerpt="文件已变化，需重读" if state=="stale" else text[max(0,pos-90):pos+180]))
            if len(hits) >= 12:
                break
    try:
        if "before" not in args:
            scan(store.number,previous)
        if not store.session:
            return {"hits":hits}
        store.session.store.open_session(store.session.id)
        if not _local_entry(store.session.raw,stat.S_ISDIR,optional=True):
            return {"hits":hits}
        remaining = SEARCH_BYTE_LIMIT
        for n in range(before-1,max(0,before-513),-1):
            if len(hits)>=12 or remaining<=0:
                return {"hits":sorted(hits,key=lambda h:h["turn"]),"before":n+1}
            path = store.session.raw / f"{n:08}.json"
            info = _local_entry(path,stat.S_ISREG,optional=True)
            if not info or info.st_nlink != 1 or info.st_size > SEARCH_BYTE_LIMIT:
                continue
            # 本页余额不足时保留当前轮，下一页从这一轮开始重新计算额度。
            if info.st_size > remaining:
                return {"hits":sorted(hits,key=lambda h:h["turn"]),"before":n+1}
            remaining -= info.st_size
            items = json.loads(path.read_text(encoding="utf8"))
            if items[-1].get("workspace",store.workspace) == store.workspace:
                scan(n,items)
                if len(hits)<12:
                    products = items[-1].get("task",{}).get("products",{})
                    scan(n,[dict(role="assistant",content=value) for value in products.values()])
        return {"hits":sorted(hits,key=lambda h:h["turn"]), "before":max(1,before-512) if before>513 else None}
    except (OSError, MemoryError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return {"error":"无法安全检索历史。"}
