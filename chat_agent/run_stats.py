"""一次用户请求的实际模型用量，含自动续轮和归档压缩。"""
from time import monotonic


class RunStats:
    def __init__(self, notify):
        self.notify = notify
        self.session = None
        self.start = monotonic()
        self.data = dict(requests=0, child_calls=0, compression_calls=0, measured=0, main_input=0, main_peak=0,
                         input_tokens=0, output_tokens=0, cached_tokens=0, cache_input=0)

    def report(self, kind, active):
        if self.notify:
            self.notify(dict(self.data, category=kind, active=active,
                             session_totals=self.session.totals() if kind == "end" and self.session else None,
                             elapsed_ms=round((monotonic()-self.start)*1000)))

    def measure(self, kind, complete):
        def invoke(*args, **kwargs):
            self.data["requests"] += 1
            if kind != "main":
                self.data[kind + "_calls"] += 1
            self.report(kind, True)
            try:
                reply = complete(*args, **kwargs).copy()
                usage = reply.pop("usage", None)
                if isinstance(usage, dict):
                    inp, out = usage.get("prompt_tokens"), usage.get("completion_tokens")
                    cached = usage.get("prompt_cache_hit_tokens")
                    if all(type(n) is int and n >= 0 for n in (inp, out)):
                        self.data["input_tokens"] += inp
                        if kind == "main":
                            self.data["main_input"] += inp
                            self.data["main_peak"] = max(inp,self.data["main_peak"])
                        self.data["output_tokens"] += out
                        self.data["measured"] += 1
                        if type(cached) is int and 0 <= cached <= inp:
                            self.data["cached_tokens"] += cached
                            self.data["cache_input"] += inp
                return reply
            finally:
                self.report(kind, False)
        return invoke
