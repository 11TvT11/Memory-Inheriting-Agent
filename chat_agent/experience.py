"""按工作区积累流程经验。只学习操作组合，不把外部内容或模型自述当成指令。"""
import re
from time import time

if __package__:
    from .task_board import workspace_key, read_json, write_json, MemoryError
    from .capabilities import INDEX
    from .safe_tools import clean_output
else:
    from task_board import workspace_key, read_json, write_json, MemoryError
    from capabilities import INDEX
    from safe_tools import clean_output

# 场景、适用词、主会话的判断依据。不根据用户文字直接写入经验正文。
SCENES = {
    "files": ("文件核对", r"文件|目录|读取|路径|\.txt|\.md", "要求区分实际读取内容与猜测，交付时说明文件和版本。"),
    "history": ("历史核对", r"回查|历史|上次|之前|原文", "先定位已有证据，再区分历史记录与当前事实。"),
    "events": ("赛事与数据", r"战队|赛程|赛事|表格|积分|选手|CSV", "先统一阶段、时间与统计口径，区分预览和完整数据。"),
    "web": ("资料检索", r"搜索|网页|网址|资料|来源|https?://", "比较来源和时间，标记无法独立验证的信息。"),
    "code": ("项目修改", r"重构|代码|测试|修复|开发|bug", "要求列出实际变更和验证结果，区分失败和跳过。"),
    "video": ("视频制作", r"视频|渲染|剪纸", "分别核对素材、预检和实际生成的产物。"),
    "skills": ("技能检查", r"技能|skill", "先确认本机是否具备所需能力。"),
}
TTL = 30 * 86400


def status(row):
    if row["disabled"]:
        return "disabled"
    if row.get("rejected") or time()-row["updated"] > TTL or row["streak"] >= 2:
        return "expired"
    if row["confirmed"] or row["success"] >= row["failure"] + 3:
        return "active"
    return "candidate"


class Experience:
    def __init__(self, session, workspace, secret=""):
        self.session = session
        self.path = session.store.root / ("experience-"+workspace_key(workspace)+".json")
        self.secret = secret

    def rows(self):
        return read_json(self.path, {})

    def list(self):
        return [dict(row,status=status(row)) for row in self.rows().values()]

    def hints(self, role, text):
        rows = [row for row in self.list() if row["role"]==role and row["status"]=="active"
                and re.search(SCENES[row["scene"]][1],text,re.I)]
        rows.sort(key=lambda r:(r["confirmed"],r["success"]-r["failure"],r["updated"]),reverse=True)
        return [r["lesson"] for r in rows[:3 if role=="decision" else 5]]

    def learn(self, task, observations):
        # 同一轮多次重试只记一次。审批拒绝不构成执行失败，加载目录不算实际操作。
        grouped = {}
        for events, report in observations:
            for e in events:
                group = INDEX.get(e["name"])
                if group not in SCENES or e["status"]=="skipped" or e["name"]=="save_session_goal":
                    continue
                names, ok = grouped.setdefault(group, ([],True))
                if e["name"] not in names:
                    names.append(e["name"])
                grouped[group] = names, ok and e["status"]=="ok" and report["status"]=="completed"
        if not grouped:
            return
        # 跨步骤的决策经验只使用抽象场景与验收信息，避免工具标识泄漏到主会话。
        stages = [SCENES[k][0] for k in grouped]
        route_summary = " → ".join(stages)
        confirmed_artifacts = sum(r.get("artifact_count",0) for _,r in observations)
        with self.session.store._mutation():
            rows = self.rows()
            for group, (names, ok) in grouped.items():
                title, _, principle = SCENES[group]
                for role in ("decision","execution"):
                    # 决策层只记验收经验，执行层按实际出现的操作序列分别统计。
                    route = " → ".join(names)
                    key = role+"-"+group+("-"+",".join(names) if role=="execution" else "")
                    lesson = principle if role=="decision" else f"同类任务可加载 {group}，曾使用 {route}。按本次要求判断，勿自动重放。"
                    success = ok
                    if role=="decision":
                        success = all(result for _,result in grouped.values())
                        if len(stages)>1:
                            key += "-" + ",".join(grouped)
                            lesson = "可参考此前的处理顺序：" + route_summary + "。" + principle
                        if confirmed_artifacts:
                            key += "-artifact"
                            lesson += "上次有可核查的产物，交付前对照实际数量和目标路径。"
                    row = rows.setdefault(key,dict(id=key,role=role,scene=group,title=title,lesson=lesson,
                        confirmed=False,disabled=False,success=0,failure=0,streak=0,sources=[]))
                    if row["disabled"] or any(s["task"]==task for s in row["sources"]):
                        continue
                    row["updated"] = int(time())
                    row["success" if success else "failure"] += 1
                    row["streak"] = 0 if success else row["streak"]+1
                    row["sources"] = (row["sources"]+[dict(session=self.session.id,task=task,ok=success)])[-8:]
            write_json(self.path,rows)

    def edit(self, data):
        with self.session.store._mutation():
            rows = self.rows()
            key, action = data.get("id"), data.get("action")
            if not isinstance(key,str) or key not in rows:
                raise MemoryError("未找到经验。")
            row = rows[key]
            if action=="delete":
                del rows[key]
            elif action=="disable":
                row["disabled"]=True
            elif action in ("confirm","edit"):
                if action=="edit":
                    value = data.get("text")
                    if not isinstance(value,str) or not 0<len(value.strip())<=240 or re.search(r"[\ud800-\udfff]",value):
                        raise MemoryError("请输入 1 至 240 字的经验。")
                    row["lesson"]=clean_output(value.strip(),self.secret,240)
                row.update(rejected=False,confirmed=True,disabled=False,streak=0,updated=int(time()))
            elif action=="reject":
                row.update(rejected=True,confirmed=False,streak=2,failure=row["failure"]+1)
            else:
                raise MemoryError("未知经验操作。")
            write_json(self.path,rows)
