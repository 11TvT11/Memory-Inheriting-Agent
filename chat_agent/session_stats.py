"""本地会话用量和分流反馈。仅存计数、耗时和工具名，不存提示词或工具正文。"""
import json
import logging
import stat
from time import monotonic

if __package__:
    from .memory import MemoryError, _atomic_write, _local_entry
else:
    from memory import MemoryError, _atomic_write, _local_entry


def _sum(target, values):
    for key, value in values.items():
        if type(value) is not int or value < 0:
            raise ValueError
        target[key] = target.get(key, 0) + value


class SessionStats:
    def __init__(self, session, model):
        self.session = session
        self.model = model
        self.records = {}
        self.history = {}
        self.writable = False
        if session is None:
            return
        self.path = session.path / "usage.json"
        try:
            session.store.open_session(session.id)
            info = _local_entry(self.path, stat.S_ISREG, optional=True)
            if info:
                if info.st_nlink != 1 or info.st_size > 1024 * 1024:
                    raise ValueError
                records = json.loads(self.path.read_text(encoding="utf-8"))
                for group in records.values():
                    _sum({}, group["totals"])
                    for counters in group["tools"].values():
                        _sum({}, counters)
                    for samples in group["recent"].values():
                        if not isinstance(samples, list) or any(type(v) is not int or v not in (0,1,2) for v in samples):
                            raise ValueError
                self.records = records
            self.writable = True
        except (OSError, MemoryError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            logging.getLogger("chat_agent").warning("会话统计不可用，保留原文件并使用默认分流。")

    def totals(self):
        result = {}
        for group in self.records.values():
            values = group["totals"].copy()
            result["main_peak"] = max(result.get("main_peak",0),values.pop("main_peak",0))
            _sum(result, values)
        return result

    def direct_limit(self, tool, default):
        # 只在同一模型和工具的近期中等结果上学习。直传样本也占滑动窗口，过期后恢复试探。
        recent = self.records.get(self.model, {}).get("recent", {}).get(tool, [])
        attempts = recent.count(1) + recent.count(2)
        if attempts >= 4 and recent.count(2) * 2 >= attempts:
            return max(default, 8000)
        return default

    def observe(self, tool, ref, size, delegated, tokens, elapsed, fallback):
        if not self.writable:
            return
        self.history[ref] = dict(tool=tool, size=size, delegated=delegated, tokens=tokens,
                                 elapsed=elapsed, fallback=fallback, reads=0)

    def recall(self, ref):
        if isinstance(ref, str) and ref in self.history:
            self.history[ref]["reads"] += 1

    def save(self, stats, completed):
        if not self.writable:
            return
        group = self.records.setdefault(self.model, dict(totals={}, tools={}, recent={}))
        values = stats.data.copy()
        group["totals"]["main_peak"] = max(group["totals"].get("main_peak",0),values.pop("main_peak",0))
        _sum(group["totals"], dict(values, runs=1, completed=int(completed),
                                   elapsed_ms=round((monotonic()-stats.start)*1000)))
        for row in self.history.values():
            tool = row["tool"]
            _sum(group["tools"].setdefault(tool, {}), dict(results=1, reads=row["reads"],
                 delegated=int(row["delegated"]), child_tokens=row["tokens"], processing_ms=row["elapsed"]))
            if completed and 5000 < row["size"] <= 8000:
                recent = group["recent"].setdefault(tool, [])
                # 0 为直传，1 为有效摘要，2 为回查、回退或高成本摘要。
                expensive = row["reads"] or row["fallback"] or (
                    row["elapsed"] >= 3000 and row["tokens"] >= row["size"])
                recent.append(0 if not row["delegated"] else 2 if expensive else 1)
                del recent[:-12]
        try:
            self.session.store.open_session(self.session.id)
            _atomic_write(self.path, json.dumps(self.records, ensure_ascii=False))
        except (OSError, MemoryError, UnicodeError):
            logging.getLogger("chat_agent").warning("本轮统计未写入，对话处理不受影响。")
