"""按工作区积累流程经验。只学习操作组合，不把外部内容或模型自述当成指令。"""
import re
import json
from hashlib import sha256
from uuid import uuid4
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
    if row.get("review") and not row["confirmed"]:
        return "candidate"
    if row["confirmed"] or row["success"] >= row["failure"] + 3:
        return "active"
    return "candidate"


class Experience:
    def __init__(self, session, workspace, secret=""):
        self.session = session
        self.path = session.store.root / ("experience-"+workspace_key(workspace)+".json")
        self.secret = secret
        self.flows = session.store.root / ("workflows-"+workspace_key(workspace)+".json")

    def rows(self):
        return read_json(self.path, {})

    def list(self):
        return [dict(row,status=status(row)) for row in self.rows().values()]

    def hints(self, role, text):
        rows = [row for row in self.list() if row["role"]==role and row["status"]=="active"
                and re.search(SCENES[row["scene"]][1],text,re.I)]
        rows.sort(key=lambda r:(r["confirmed"],r["success"]-r["failure"],r["updated"]),reverse=True)
        return [r["lesson"] for r in rows[:3 if role=="decision" else 5]]

    def learn(self, task, observations, *, review=False, corrected=False):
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
                # 只在指正或验收异常时复盘，不保存用户原话，不自动启用建议。
                if review and (corrected or not ok):
                    role = "decision" if corrected else "execution"
                    key = "review-"+role+"-"+group
                    lesson = ("收到补充后，逐项核对旧计划与新验收条件，保留仍有效的进度。"
                              if corrected else "先核对上次未完成的步骤和已取得的结果，再决定是否重试。")
                    row = rows.setdefault(key,dict(id=key,role=role,scene=group,title=title+"复盘",
                        lesson=lesson,review=True,confirmed=False,disabled=False,
                        success=0,failure=0,streak=0,sources=[]))
                    if not row["disabled"] and not any(s["task"]==task for s in row["sources"]):
                        row["updated"]=int(time())
                        row["success" if ok else "failure"]+=1
                        row["sources"]=(row["sources"]+[dict(session=self.session.id,task=task,ok=ok)])[-8:]
            write_json(self.path,rows)

    def edit(self, data):
        with self.session.store._mutation():
            rows = self.rows()
            key, action = data.get("id"), data.get("action")
            if action=="teach":
                role,scene=data.get("role"),data.get("scene")
                if role not in ("decision","execution") or not isinstance(scene,str) or scene not in SCENES:
                    raise MemoryError("请选择经验角色和适用场景。")
                key="user-"+uuid4().hex
                rows[key]=dict(id=key,role=role,scene=scene,title=SCENES[scene][0]+" · 用户教授",
                               success=0,failure=0,sources=[],feedback="up")
                action="edit"
            if not isinstance(key,str) or key not in rows:
                raise MemoryError("未找到经验。")
            row = rows[key]
            if action=="delete":
                del rows[key]
            elif action=="disable":
                row["disabled"]=True
            elif action in ("confirm","edit","up"):
                if action=="edit":
                    value = data.get("text")
                    if not isinstance(value,str) or not 0<len(value.strip())<=240 or re.search(r"[\ud800-\udfff]",value):
                        raise MemoryError("请输入 1 至 240 字的经验。")
                    row["lesson"]=clean_output(value.strip(),self.secret,240)
                row.update(rejected=False,confirmed=True,disabled=False,streak=0,updated=int(time()),feedback="up")
            elif action=="down":
                # 用户意见独立于执行成功率，反复点踩也不累加工具失败次数。
                row.update(rejected=True,confirmed=False,feedback="down",updated=int(time()))
            elif action=="reject":
                row.update(rejected=True,confirmed=False,streak=2,failure=row["failure"]+1)
            else:
                raise MemoryError("未知经验操作。")
            write_json(self.path,rows)

    def preload(self,text):
        """只预加载稳定场景的定义，不执行经验中的命令。"""
        rows = sorted(self.list(),key=lambda r:r["success"]-r["failure"],reverse=True)
        return list(dict.fromkeys(r["scene"] for r in rows if r["role"]=="execution"
            and r["status"]=="active" and r["success"]>=3 and r["success"]>=4*r["failure"]
            and re.search(SCENES[r["scene"]][1],text,re.I)))[:2]

    def workflows(self):
        items=list(read_json(self.flows,{}).values())
        for row in items:
            if row["status"]=="approved" and time()-row["updated"]>TTL:
                row["status"]="expired"
        return items

    def vote(self,key,approve):
        with self.session.store._mutation():
            rows=read_json(self.flows,{})
            if not isinstance(key,str) or key not in rows or type(approve)!=bool:
                raise MemoryError("请选择已有流程并明确确认或停用。")
            row=rows[key]
            row["status"]="approved" if approve else "disabled"
            row["updated"]=int(time())
            write_json(self.flows,rows)

    @staticmethod
    def signature(text):
        return sha256(text.strip().encode()).hexdigest()

    def candidate(self,run,text,records):
        """只学习参数明确且全部成功的本地只读序列。原文、网络操作和授权不进入流程。"""
        steps=[]
        for item in records:
            for call in item.get("tool_calls",[]):
                fn=call["function"]
                if fn["name"]=="load_tool_group":
                    continue
                if fn["name"]!="read_local_file":
                    return
                args=json.loads(fn["arguments"])
                path=args.get("path","")
                if not path or clean_output(path,self.secret,240)!=path:
                    return
                steps.append(args)
        if not 2<=len(steps)<=6:
            return
        signature=self.signature(text)
        key=self.signature(signature+json.dumps(steps,sort_keys=True))
        with self.session.store._mutation():
            rows=read_json(self.flows,{})
            row=rows.setdefault(key,dict(id=key,signature=signature,steps=steps,status="candidate",count=0))
            if row.get("last")!=run:
                if row["status"]=="approved" and time()-row["updated"]>TTL:
                    row["status"]="expired"
                row.update(last=run,count=row["count"]+1,updated=int(time()))
                write_json(self.flows,rows)

    def replay(self,text):
        signature=self.signature(text)
        for row in self.workflows():
            if (row["status"]=="approved" and row["signature"]==signature
                    and time()-row["updated"]<=TTL and 2<=len(row["steps"])<=6):
                return dict(tool_calls=[dict(id="flow_"+uuid4().hex,type="function",
                    function=dict(name="read_local_file",arguments=json.dumps(args,ensure_ascii=False)))
                    for args in row["steps"]])
