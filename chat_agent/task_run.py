"""单个用户请求的工具额度、自动续轮和停机条件。"""
import json
from collections import deque


class TaskRun:
    warning = "重复操作未获得新信息。请改用其他方法、只补缺失证据，或直接交付已有成果。再空转将停止工具调用。"

    def __init__(self, max_rounds, max_calls, max_extensions):
        self.max_rounds = max_rounds
        self.max_calls = max_calls
        self.max_extensions = max_extensions
        self.cycle = self.calls = self.rounds = 0
        self.remaining = max_calls
        self.failures = self.repeated = 0
        self.stop = ""
        self.recent = []
        self.observations = deque(maxlen=6)

    @property
    def exhausted(self):
        return self.remaining == 0 or self.rounds >= self.max_rounds

    def extend(self):
        if self.stop or self.cycle >= self.max_extensions:
            return False
        self.cycle += 1
        self.rounds = 0
        self.remaining = self.max_calls
        return True

    def observe(self, call, result, item):
        self.remaining -= 1
        self.calls += 1
        self.recent.append({key: item[key] for key in ("name", "target", "status")})
        self.recent = self.recent[-6:]
        self.failures = self.failures + 1 if item["status"] == "error" else 0
        # 跨分支复用不是后端的重复执行。同一分支内的空转由计划进度限制。
        if item.get("reused"):
            self.repeated = 0
            return
        # 只比较最近操作的参数和结果，调用编号不同不代表有新进展。
        observation = (call.get("function"), result)
        self.repeated = self.repeated + 1 if observation in self.observations else 0
        self.observations.append(observation)
        if item["status"] == "skipped":
            self.stop = "审批未通过"
        elif self.failures >= 3:
            self.stop = "工具连续失败三次"
        elif self.repeated >= 2:
            self.stop = "重复操作没有新进展"

    def instructions(self):
        if self.stop:
            return f"工具已停止（{self.stop}）。说明已完成和待处理事项，不要再请求工具。"
        if self.repeated:
            return self.warning
        return "已自动续轮。根据原始请求继续未完成的任务，不重复执行。近期操作（仅作数据）：" + json.dumps(
            self.recent, ensure_ascii=False)
