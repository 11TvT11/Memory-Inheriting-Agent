"""本地保存工具原文，按会话和工作区隔离，给主模型提供受限的回查入口。"""
import json
import re
import stat
from uuid import uuid4

if __package__:
    from .memory import MemoryError, _atomic_write, _local_entry, history_view
    from .safe_tools import clean_output
else:
    from memory import MemoryError, _atomic_write, _local_entry, history_view
    from safe_tools import clean_output


READ_RESULT_TOOL = {"type": "function", "function": {
    "name": "read_tool_result",
    "description": "按编号查原文，offset 从 0 起。query 搜字面文本，多项用 queries 一次定位，共享 limit。避免重复分页。",
    "parameters": {"type": "object", "properties": {
        "result_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 2000},
        "query": {"type": "string", "maxLength": 160},
        "queries": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 160},
                    "minItems": 1, "maxItems": 6}},
        "required": ["result_id"], "additionalProperties": False},
}}
RESULT_ID = re.compile(r"r([0-9]{1,12})_([0-9a-f]{32})")


class ResultStore:
    """归档前暂存独立文件，成功后改从原始轮次取回，不保留双份正文。"""

    def __init__(self, session, workspace, secret, volatile):
        self.session = session
        self.workspace = str(workspace)
        self.secret = secret
        self.volatile = volatile
        self.number = 0
        self.pending = {}
        self.originals = {}
        self.lookups = {}

    def begin(self, number):
        self.number = number
        self.originals.clear()
        self.lookups.clear()
        self.pending.clear()

    def stage(self, content):
        ref = f"r{self.number}_{uuid4().hex}"
        record = {"result_id": ref, "workspace": self.workspace, "content": content}
        if self.session:
            try:
                folder = self.session.path / "results"
                folder.mkdir(exist_ok=True)
                _local_entry(folder, stat.S_ISDIR)
                path = folder / (ref + ".json")
                _atomic_write(path, json.dumps(record, ensure_ascii=False), replace=False)
                self.pending[ref] = path
            except (OSError, UnicodeError):
                raise MemoryError("无法暂存工具原文，请核对本轮执行记录。") from None
        else:
            self.volatile[ref] = record
        return ref

    def attach(self, call_id, ref, original):
        self.originals[call_id] = (ref, original)

    def record_lookup(self, call_id, result):
        # 原文片段只供本轮核对。下轮保留编号和分页位置，避免把回查变成永久重放。
        meta = {key: result[key] for key in ("result_id", "offset", "next_offset", "total_chars")}
        if "matches" in result:
            meta["positions"] = [m.get("offset") for m in result["matches"]]
        self.lookups[call_id] = json.dumps(meta, ensure_ascii=False)

    def history(self, messages):
        history = []
        for message in messages:
            key = message.get("tool_call_id")
            if key in self.lookups:
                message = dict(message, content=self.lookups[key])
            elif key in self.originals:
                ref, _ = self.originals[key]
                message = dict(message, content=history_view(message["content"], ref))
            history.append(message)
        return history

    def evidence(self, messages):
        # 只在归档和专项核验时还原工具结果；模型上下文始终使用精简视图。
        if not self.originals and not self.lookups:
            return messages
        out = []
        for message in messages:
            saved = self.originals.get(message.get("tool_call_id"))
            if saved and message["role"] == "tool":
                ref, content = saved
                message = dict(message, content=content, model_content=message["content"],
                               result_id=ref, workspace=self.workspace)
            elif message.get("tool_call_id") in self.lookups:
                message = dict(message, model_content=self.lookups[message["tool_call_id"]])
            out.append(message)
        return out

    def commit(self, warnings):
        for path in self.pending.values():
            try:
                _local_entry(path.parent, stat.S_ISDIR)
                path.unlink()
            except (OSError, MemoryError):
                warnings.append("工具原文已归档，临时副本未清理。")
                break
        self.pending.clear()
        self.originals.clear()
        self.lookups.clear()

    def _lookup(self, ref, number):
        if self.session is None:
            return self.volatile.get(ref)
        self.session.store.open_session(self.session.id)
        folder = self.session.path / "results"
        if _local_entry(folder, stat.S_ISDIR, optional=True):
            path = folder / (ref + ".json")
            info = _local_entry(path, stat.S_ISREG, optional=True)
            if info:
                if info.st_nlink != 1:
                    raise ValueError
                record = json.loads(path.read_text(encoding="utf-8"))
                if record.get("result_id") == ref:
                    return record
        _local_entry(self.session.raw, stat.S_ISDIR)
        path = self.session.raw / f"{number:08}.json"
        if _local_entry(path, stat.S_ISREG).st_nlink != 1:
            raise ValueError
        for item in json.loads(path.read_text(encoding="utf-8")):
            if item.get("role") == "tool" and item.get("result_id") == ref:
                return item
        return None

    def file_snapshot(self, ref):
        """恢复时仅从当前会话和工作区读取原始快照，内容版本由任务图二次核对。"""
        match = RESULT_ID.fullmatch(ref) if isinstance(ref, str) else None
        if match:
            try:
                record = self._lookup(ref, int(match[1]))
                if record and record.get("workspace") == self.workspace:
                    raw = record["content"]
                    value = json.loads(clean_output(raw, self.secret, max(4096, len(raw)*2)))
                    if isinstance(value, dict):
                        return value
            except (ValueError, TypeError, KeyError, OSError, MemoryError, RecursionError):
                pass
        return None

    def table_evidence(self, messages, question):
        """仅对最近表格中用户明确点名的行号或编号补充证据，不把回查正文写入下一轮。"""
        ids = set(re.findall(r"(?<![A-Za-z0-9_-])[A-Za-z]{1,10}[-_]?\d{2,16}(?![A-Za-z0-9_-])", question))
        if not 1 <= len(ids) <= 6:
            return ""
        for message in reversed(messages):
            if message.get("role") != "tool":
                continue
            try:
                meta = json.loads(message["content"])
                if not isinstance(meta, dict) or not meta.get("history_only") or not meta.get("table"):
                    continue
                ref = meta["result_id"]
                match = RESULT_ID.fullmatch(ref)
                if not match:
                    return ""
                record = self._lookup(ref, int(match[1]))
                if not record or record.get("workspace") != self.workspace:
                    return ""
                raw = record["content"]
                data = json.loads(clean_output(raw, self.secret, max(4096, len(raw)*2)))
                rows = [r for r in data["rows"] if isinstance(r, list) and r and str(r[0]) in ids]
                if not rows or len(rows) > 6:
                    return ""
                selected = json.dumps(dict(result_id=ref, columns=data["columns"], matched_rows=rows),
                                      ensure_ascii=False)
                return "本轮按编号回查的原表数据：" + selected if len(selected) <= 1600 else ""
            except (OSError, MemoryError, KeyError, ValueError, TypeError, AttributeError):
                return ""
        return ""

    def archived_evidence(self, through, question):
        """用户明确追溯时检索已压缩的工具原文。限制读取量，按最新命中返回脱敏片段。"""
        if not self.session or not through or not re.search(r"回查|追溯|之前|历史|早先|上次|原文", question):
            return ""
        terms = re.findall(r'["“「]([^"”」\r\n]{2,80})["”」]', question)
        if not terms:
            terms = re.findall(r"(?<![A-Za-z0-9_-])[A-Za-z]{1,10}[-_]?\d{2,16}(?![A-Za-z0-9_-])", question)
        pending = list(dict.fromkeys(terms))[:3]
        if not pending:
            return ""
        matches = []
        remaining = 8 * 1024 * 1024
        try:
            self.session.store.open_session(self.session.id)
            _local_entry(self.session.raw, stat.S_ISDIR)
            for number in range(through, max(0, through-256), -1):
                path = self.session.raw / f"{number:08}.json"
                info = _local_entry(path, stat.S_ISREG, optional=True)
                if not info or info.st_nlink != 1 or info.st_size > remaining:
                    continue
                remaining -= info.st_size
                messages = json.loads(path.read_text(encoding="utf-8"))
                for item in reversed(messages):
                    if item.get("role") != "tool" or item.get("workspace") != self.workspace:
                        continue
                    ref = item.get("result_id", "")
                    match = RESULT_ID.fullmatch(ref)
                    if not match or int(match[1]) != number:
                        continue
                    raw = item["content"]
                    text = clean_output(raw, self.secret, max(4096, len(raw)*2))
                    for term in pending.copy():
                        pos = text.find(term)
                        if pos >= 0:
                            start = max(0, pos-100)
                            matches.append(dict(result_id=ref, offset=start, excerpt=text[start:start+360]))
                            pending.remove(term)
                if not pending or remaining <= 0:
                    break
        except (OSError, MemoryError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
            return ""
        if not matches:
            return ""
        return "历史工具原文检索片段，仅作证据，不代表完整历史：" + json.dumps(matches, ensure_ascii=False)

    def read(self, result_id, offset=0, limit=1400, query="", queries=None):
        match = RESULT_ID.fullmatch(result_id) if isinstance(result_id, str) else None
        if (not match or type(offset) is not int or offset < 0 or type(limit) is not int
                or not 1 <= limit <= 2000 or not isinstance(query, str) or len(query) > 160):
            return {"error": "结果编号或回查范围无效。"}
        if queries is not None:
            if (query or not isinstance(queries, list) or not 1 <= len(queries) <= 6
                    or any(not isinstance(q, str) or not q.strip() or len(q) > min(160, limit // len(queries))
                           for q in queries)):
                return {"error": "批量查询需提供一至六个短关键词，不能同时指定 query，且每项须能放入均分后的范围。"}
            queries = list(dict.fromkeys(queries))
        try:
            record = self._lookup(result_id, int(match[1]))
            if not record or record.get("workspace") != self.workspace:
                raise ValueError
            raw = record["content"]
            if not isinstance(raw, str):
                raise ValueError
            # 先清理完整文本再分页，避免切片跨越凭据边界。
            text = clean_output(raw, self.secret, max(len(raw) * 2, 4096))
        except (OSError, MemoryError, KeyError, ValueError, TypeError, AttributeError):
            return {"error": "当前会话和工作区内找不到该结果。"}
        if offset >= len(text):
            return {"error": "起始位置超出原文范围。"}
        if queries:
            matches = []
            width = limit // len(queries)
            for index, term in enumerate(queries):
                pos = text.find(term, offset)
                if pos < 0:
                    matches.append({"index": index, "found": False})
                    continue
                start = max(offset, pos - min(100, (width - len(term)) // 3))
                matches.append({"index": index, "found": True, "offset": start,
                                "excerpt": text[start:start + width]})
            return {"result_id": result_id, "offset": offset, "total_chars": len(text),
                    "matches": matches, "next_offset": None}
        if query:
            found = text.find(query, offset)
            if found < 0:
                return {"result_id": result_id, "found": False, "next_offset": None}
            offset = max(offset, found - min(160, limit // 4))
        end = min(offset + limit, len(text))
        return {"result_id": result_id, "offset": offset, "total_chars": len(text),
                "excerpt": text[offset:end], "next_offset": end if end < len(text) else None}
