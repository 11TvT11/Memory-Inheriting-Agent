"""记录可能产生外部影响的操作，程序中断后不自动重放未归档的操作。"""
import json
import re
import stat
from datetime import datetime, timezone

if __package__:
    from .memory import MemoryError, SECRET, _atomic_write, _local_entry
else:
    from memory import MemoryError, SECRET, _atomic_write, _local_entry


class ExecutionJournal:
    def __init__(self, session, turn_id, workspace, secret):
        self.directory = session.path / "executions"
        self.path = self.directory / (turn_id + ".pending")
        self.previous = []
        self.unknown_steps = []
        self.secret = secret
        self.data = {"workspace": self._clean(str(workspace)), "steps": []}

    def _clean(self, text):
        if self.secret:
            text = text.replace(self.secret, "[已隐藏]")
        return SECRET.sub("[已隐藏]", text)

    def recover(self, runs=None):
        try:
            if not _local_entry(self.directory, stat.S_ISDIR, optional=True):
                return ""
            self.previous = sorted(p for p in self.directory.iterdir()
                                   if (runs is None or p.stem in runs) and re.fullmatch(r"[0-9a-f]{32}\.pending", p.name))
            if not self.previous:
                return ""
            selected = []
            lines = []
            for path in self.previous:
                if _local_entry(path, stat.S_ISREG).st_size > 1024 * 1024:
                    raise ValueError()
                data = json.loads(path.read_text(encoding="utf-8"))
                if data["workspace"] != self.data["workspace"]:
                    continue
                selected.append(path)
                lines.append("工作区 " + data["workspace"])
                point = data.get("checkpoint")
                if data.get("tree"):
                    lines.append("近期任务 " + json.dumps(data["tree"][-4:], ensure_ascii=False)[:700])
                if data.get("reports"):
                    lines.append("已完成的子任务 " + json.dumps(data["reports"][-1], ensure_ascii=False)[:500])
                if point:
                    lines.append("中断检查点 " + json.dumps(point, ensure_ascii=False)[:1400])
                for step in data["steps"]:
                    if step["status"]=="unknown":
                        self.unknown_steps.append(step)
                    lines.append(f"{step['name']} {step['target']} [{step['status']}] {step.get('job_id', '')}")
                if point and point.get("result_ids"):
                    lines.append("可回查原文编号：" + ", ".join(point["result_ids"][-6:]))
            self.previous = selected
            if not selected:
                return ""
            return self._clean("有未归档的工具操作，请先核对实际结果，勿直接重复执行。"
                               "unknown 表示结果未知。详见会话 executions 目录。\n"
                               + "\n".join(lines)[-1800:])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise MemoryError("无法读取中断记录，请检查会话 executions 目录。") from None

    def verified_unknown_steps(self, observations):
        """逐个匹配未决操作，读取其他文件或检索历史不能证明原文件已经核对。"""
        events = [event for batch, _ in observations for event in batch
                  if event["status"] == "ok" and event["name"] != "load_tool_group"]
        for step in self.unknown_steps:
            target = step["target"]
            # 项目测试固定在当前工作区执行，没有单独的目标文件。
            if step["name"] == "run_project_tests":
                if not any(e["name"] == "run_project_tests" for e in events):
                    return False
                continue
            if not target or target.endswith("…"):
                return False
            if step["name"] in ("write_code", "edit_code"):
                if not any(e["name"] == "read_local_file" and e["target"] == target for e in events):
                    return False
            elif not any(e["target"] == target and e["name"] in (step["name"], "run_cli", "read_local_file")
                         for e in events):
                return False
        return True

    def checkpoint(self, reason, task, goal, working, run):
        """保存恢复所需的目标、进度和操作定位信息，不保存工具正文或审批权限。"""
        self.data["checkpoint"] = {
            "result_ids": working.result_ids[-12:],
            "reason": reason, "cycle": run.cycle, "calls": run.calls,
            "request": self._clean(task)[:600], "goal": self._clean(goal or "")[:600],
            "summary": self._clean(working.notes)[:1200],
            "recent": [{k: self._clean(v) for k, v in row.items()} for row in run.recent],
            "next": "核对最新操作及产物，从未完成的步骤继续，禁止重放审批。"}
        self._save()

    def _save(self):
        try:
            self.directory.mkdir(exist_ok=True)
            _local_entry(self.directory, stat.S_ISDIR)
            _atomic_write(self.path, json.dumps(self.data, ensure_ascii=False))
        except OSError:
            raise MemoryError("工具执行记录写入失败，请先核对工作区，避免重复操作。") from None

    def begin(self, item):
        self.data["steps"].append({"name": item["name"], "target": self._clean(item["target"]),
                                    "started": datetime.now(timezone.utc).isoformat(), "status": "unknown"})
        self._save()

    def track_approval(self, approve):
        """先持久化用户在界面上的实际审批决定，再允许工具应用更改。"""
        def decide(request):
            allowed = approve(request) is True
            self.data["steps"][-1]["approved"] = allowed
            self._save()
            return allowed
        return decide

    def finish(self, item, result):
        step = self.data["steps"][-1]
        step["status"] = item["status"]
        job_id = result.get("job_id")
        if isinstance(job_id, str) and re.fullmatch("[0-9a-f]{32}", job_id):
            step["job_id"] = job_id
        self._save()

    def commit(self, warnings, reconciled=True):
        # 完整对话已保存本轮成功的调用，保留先前中断的记录以便核查。
        try:
            if "checkpoint" in self.data:
                self.path.rename(self.path.with_suffix(".completed"))
            elif self.data["steps"]:
                self.path.unlink()
            for path in self.previous if reconciled else ():
                path.rename(path.with_suffix(".recovered"))
        except OSError:
            warnings.append("对话已保存，但执行记录未清理，下轮请核对是否已完成。")
