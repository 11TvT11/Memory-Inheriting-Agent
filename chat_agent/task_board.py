"""会话的任务板独立于对话轮次，指正按版本追加，成功提交后才确认消费。"""
import json
import re
import stat
from time import time
from hashlib import sha256
from pathlib import Path

if __package__:
    from .state_store import StateStore, dependencies
    from .memory import _local_entry, _atomic_write, MemoryError
    from .safe_tools import clean_output
else:
    from state_store import StateStore, dependencies
    from memory import _local_entry, _atomic_write, MemoryError
    from safe_tools import clean_output


def workspace_key(workspace):
    return sha256(str(Path(workspace).resolve()).encode()).hexdigest()[:24]


def read_json(path, default):
    try:
        info = _local_entry(path, stat.S_ISREG, optional=True)
        if not info:
            return default
        if info.st_nlink != 1:
            raise MemoryError("记录必须是独立的本地文件。")
        return json.loads(path.read_text(encoding="utf8"))
    except (ValueError, OSError) as exc:
        raise MemoryError("无法读取任务或经验记录。") from exc


def write_json(path, data):
    try:
        _atomic_write(path, json.dumps(data, ensure_ascii=False))
    except OSError as exc:
        raise MemoryError("无法保存任务或经验记录。") from exc


class TaskBoard:
    def __init__(self, session, workspace, secret=""):
        self.session = session
        self.workspace = str(workspace)
        self.secret = secret
        self.path = session.path / ("board-"+workspace_key(workspace)+".json")

        self.db = StateStore(self.path.with_suffix(".sqlite3"))

    def read(self):
        return self.db.read(self.legacy)

    def legacy(self):
        return read_json(self.path, {"version":0, "tasks":[], "updates":[]})

    def import_pending(self):
        """兼容升级前没有任务板的检查点，每条旧记录独立关联，绝不自动执行。"""
        directory = self.session.path / "executions"
        if not _local_entry(directory,stat.S_ISDIR,optional=True):
            return
        pending = [p for p in directory.glob("*.pending") if re.fullmatch("[a-f0-9]{32}",p.stem)]
        if not pending:
            return
        def change(state):
            known = {run for task in state["tasks"] for run in task["runs"]}
            for path in pending:
                if path.stem in known:
                    continue
                info = _local_entry(path,stat.S_ISREG,optional=True)
                if not info or info.st_size>1024*1024:
                    continue
                record = read_json(path,{})
                if record.get("workspace")!=self.workspace:
                    continue
                goal = record.get("checkpoint",{}).get("request") or "核对中断的操作"
                state["version"]+=1
                state["tasks"].insert(0,dict(id=path.stem,goal=goal[:600],plan=[],receipts=[],
                    runs=[path.stem],run=path.stem,status="paused",version=state["version"]))
        if any(p.stem not in {r for t in self.read()["tasks"] for r in t["runs"]} for p in pending):
            self.mutate(change,"import")

    def mutate(self,action,kind="progress"):
        return self.db.mutate(action,self.legacy,kind,getattr(self,"run",""))

    def prepare(self,turn):
        def change(state):
            state["intent"] = dict(run=self.run,task=self.task,turn=turn)
        self.mutate(change,"prepare")

    def reconcile(self):
        """调用方持有会话轮次锁。只修补已持久化的对话，不重新调用模型和工具。"""
        state = self.read()
        intent = state.get("intent")
        if not intent:
            # 持有轮次锁时，遗留的运行状态只能来自已经中断的进程。
            for task in state["tasks"]:
                if task["status"]=="running":
                    self._interrupt(task["run"])
            return
        recovered = TaskBoard(self.session,self.workspace,self.secret)
        recovered.run,recovered.task = intent["run"],intent["task"]
        recovered._finish_commit(state,intent)

    def _interrupt(self,run):
        def pause(data):
            data.pop("intent",None)
            task = next(t for t in data["tasks"] if t["run"]==run)
            task["status"]="paused"
            for step in task["plan"]:
                if step["status"]=="running":
                    step["status"]="interrupted"
        self.db.mutate(pause,self.legacy,"interrupted",run)

    def _finish_commit(self,state,intent):
        turn = intent["turn"]
        items = read_json(self.session.raw / f"{turn:08}.json",[])
        task = items[-1].get("task",{}) if items else {}
        if task.get("id")!=self.run:
            self._interrupt(self.run)
            return
        if __package__:
            from .experience import Experience
            from .executions import ExecutionJournal
        else:
            from experience import Experience
            from executions import ExecutionJournal
        journal = ExecutionJournal(self.session,self.run,self.workspace,self.secret)
        previous = next(t["runs"] for t in state["tasks"] if t["id"]==self.task)
        journal.recover([key for key in previous if key!=self.run])
        if journal.path.exists():
            journal.data["checkpoint"]={}
        journal.commit([],reconciled=task.get("reconciled",False))
        Experience(self.session,self.workspace,self.secret).learn(self.run,task.get("observations",[]),
            review=True,corrected=bool(task.get("consumed")))
        self.progress(status=task["status"],consumed=task.get("consumed",0),turn=turn,records=items)

    def select(self, text):
        """默认不消费任何旧检查点。只有明确继续或同一问题重试才关联。"""
        self.reconcile()
        self.import_pending()
        state = self.read()
        match = re.match(r"^继续任务 #([0-9a-f]{32})(?:\s|$)",text)
        pending = [t for t in state["tasks"] if t["status"] in ("paused","running","partial","failed")
                   or any(u["task"]==t["id"] and not u["applied"] for u in state["updates"])]
        if match:
            task = next((t for t in pending if t["id"]==match[1]),None)
            if not task:
                raise MemoryError("任务不在当前工作区的待处理列表中。")
            return task
        for t in reversed(pending):
            if t["status"] in ("paused","running","failed") and t["goal"] == text:
                return t
        if re.match(r"^(?:继续|恢复上次|接着做)(?:$|[，。！,\s]|上次|刚才|这个|之前|任务)",text) and len(pending)==1:
            return pending[0]

    def start(self, key, text, prior):
        def change(state):
            state["version"] += 1
            if prior:
                task = next(t for t in state["tasks"] if t["id"] == prior["id"])
                state["tasks"].remove(task)
            else:
                task = dict(id=key,goal=clean_output(text,self.secret,600),plan=[],receipts=[],runs=[])
            task.update(status="running",run=key,version=state["version"],time=int(time()))
            task["runs"].append(key)
            state["tasks"].append(task)
            # 未处理的指正与中断任务不参与淘汰。
            keep = {u["task"] for u in state["updates"] if not u["applied"]}
            state["tasks"] = [t for i,t in enumerate(state["tasks"])
                              if i>=len(state["tasks"])-40 or t["status"]!="completed" or t["id"] in keep]
            ids = {t["id"] for t in state["tasks"]}
            state["updates"] = [u for u in state["updates"] if u["task"] in ids]
            self.task = task["id"]
            self.run = key
        self.mutate(change,"start")

    def update(self, data):
        def change(state):
            text = data.get("text")
            kind = data.get("kind")
            if (kind not in ("note","adjust") or not isinstance(text,str) or not 0<len(text.strip())<=2000
                    or re.search(r"[\ud800-\udfff]",text)):
                raise MemoryError("请输入不超过 2000 字的补充要求。")
            task = next((t for t in state["tasks"] if t["id"]==data.get("task")),None)
            if not task or data.get("version") != state["version"]:
                raise MemoryError("任务状态已变化，刷新后请重新提交。")
            if sum(u["task"]==task["id"] and not u["applied"] for u in state["updates"])>=20:
                raise MemoryError("待处理补充已满，请先继续任务。")
            if data.get("run") and (task is not state["tasks"][-1] or task["status"]!="running"):
                raise MemoryError("任务已结束，请从任务板重新选择。")
            if re.search(r"停止任务|马上停|暂停执行|撤回授权|(?:不要|禁止|别再|停止)(?:再|继续)?(?:写入|修改|删除|操作|执行)",text):
                kind = "adjust"
            state["version"] += 1
            task["version"] = state["version"]
            if kind=="adjust" and task["status"]=="running":
                task["status"]="paused"
            state["updates"].append(dict(task=task["id"],version=state["version"],time=int(time()),
                                         kind=kind,text=clean_output(text.strip(),self.secret,2000),applied=False))
        return self.mutate(change,"update")

    def execution(self, node, value):
        """独立保存分支计划，不改变用户指令版本，也不跨批次覆盖。"""
        def change(state):
            task = next(t for t in state["tasks"] if t["run"] == self.run)
            entry = next(p for p in task["plan"] if p["node"] == node)
            entry["execution"] = value
        self.mutate(change, "progress")

    def communication(self,kind,item):
        def change(state):
            task = next(t for t in state["tasks"] if t["run"]==self.run)
            task.setdefault("messages",[]).append(dict(item,kind=kind,run=self.run))
        self.mutate(change,kind)

    def changes(self, after=0):
        return [u for u in self.read()["updates"] if u["task"]==self.task and u["version"]>after and not u["applied"]]

    def resume_branch(self,text):
        """分支编号只能定位当前会话和工作区的执行档案，不接受任意文件路径。"""
        match = re.match(r"^继续分支 #([a-f0-9]{32})(?:\s|$)",text)
        if not match:
            return
        for task in self.read()["tasks"]:
            for plan in task["plan"]:
                if plan.get("node")==match[1] and plan.get("turn"):
                    return {k:plan[k] for k in ("turn","objective","summary","rationale","evidence_ids",
                                                "constraints","acceptance","execution","node") if k in plan}
        raise MemoryError("当前工作区没有可恢复的已归档分支。")

    def progress(self, plan=None, report=None, status=None, consumed=0, turn=None, records=(), node=None,branch=None):
        def change(state):
            task = next(t for t in state["tasks"] if t["run"]==self.run)
            if plan:
                task["plan"].append(dict(**plan,node=node,status="running",version=task["version"],run=self.run))
            if report:
                entry = next(p for p in reversed(task["plan"]) if p.get("node")==node)
                entry.update(status=report["status"],summary=report["summary"][:300],
                             evidence_ids=report.get("evidence_ids",[]))
                if report.get("stop_reason"):
                    entry["stop_reason"] = report["stop_reason"]
                if branch:
                    entry.update({k:branch[k] for k in ("peer","batch","inherited_through","compactions") if k in branch})
                task["receipts"].extend(report.get("artifacts",[]))
            if turn is not None:
                state.pop("intent",None)
                task["turn"]=turn
                for step in task["plan"]:
                    if step.get("run")==self.run and "summary" in step:
                        step["turn"]=turn
                state["_fact"]=dict(turn=turn,refs=dependencies(records),
                                    plans=[p for p in task["plan"] if p.get("run")==self.run])
            if status:
                for item in task["plan"]:
                    if item["status"]=="running":
                        item["status"]="interrupted"
                if task["status"]!="paused" or status!="failed":
                    task["status"]=status
                for u in state["updates"]:
                    if u["task"]==self.task and u["version"]<=consumed:
                        u["applied"]=True
        self.mutate(change,"commit" if turn else status or ("dispatch" if plan else "report"))
