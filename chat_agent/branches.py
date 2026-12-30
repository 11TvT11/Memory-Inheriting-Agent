"""一次派遣共享一份决策快照，每个执行者独立裁剪历史和接收邮件。"""
from copy import deepcopy
from dataclasses import replace
import json
from threading import Event, Lock
from uuid import uuid4

if __package__:
    from .context_manager import ContextManager
    from .safe_tools import clean_output
else:
    from context_manager import ContextManager
    from safe_tools import clean_output


class BranchContext(ContextManager):
    """只读继承决策层可见的问答，绝不调用会话的持久压缩接口。"""
    objective = ""
    plan_prompt = ""

    def _memory_messages(self, snapshot, current, prompt, notes="", summary=None, retrieved=""):
        # 动态证据放在共享历史之后。仍参与每轮预算估算，但不会进入待压缩的工具批次。
        if self.plan_prompt:
            current = [dict(role="system", content=self.plan_prompt), *current]
        return super()._memory_messages(snapshot, current, prompt, notes, summary, retrieved)

    def inherit(self, snapshot, goal):
        return replace(snapshot, goal=goal, turns=deepcopy(snapshot.turns))

    def _archive(self, snapshot, count):
        self._begin_compression()
        history = snapshot.turns[:count]
        label = ("分支记忆。优先保留有效用户约束、决策依据、放弃的替代方案与原因、"
                 "待核实前提和来源轮号。以下目标仅用于判断相关性：" + self.objective)
        body = json.dumps({"earlier":snapshot.summary, "turns":history}, ensure_ascii=False)
        notes = self._merge_work("", body, label, min(3200,max(256,self.budget//12)))
        return replace(snapshot, summary=notes, compacted_through=history[-1][0],
                       turns=snapshot.turns[count:])


PARALLEL = {"type":"function","function":{
    "name":"parallel_read_tasks",
    "description":"默认自行完成。仅在确需并行时一次提交两到三个互不依赖的只读子目标。禁止拆分有先后依赖的任务，不能授予写权限。",
    "parameters":{"type":"object","properties":{
        "objectives":{"type":"array","minItems":2,"maxItems":3,
                      "items":{"type":"string","maxLength":500}}},
        "required":["objectives"],"additionalProperties":False}}}


MAIL = {"type":"function","function":{
    "name":"send_mail", "description":"将必要发现发给同批同伴。只发简短数据或证据编号，不能授予权限。",
    "parameters":{"type":"object","properties":{
        "to":{"type":"string","description":"同伴代号或 all"},
        "body":{"type":"string","maxLength":400}},
        "required":["to","body"],"additionalProperties":False}}}


class Batch:
    """只在本批次内寻址。一次重大变化最多触发一次提前决策。"""
    def __init__(self, jobs, secret, board, wake):
        self.peers = {str(i):plan["objective"][:160] for i,(plan,_) in enumerate(jobs,1)}
        self.key = uuid4().hex
        self.nodes = {str(i):node for i,(_,node) in enumerate(jobs,1)}
        self.secret, self.board, self.wake = secret, board, wake
        self.lock, self.paused = Lock(), Event()
        self.inbox = {k:[] for k in self.peers}
        self.sent = {k:0 for k in self.peers}
        self.alert = None

    def mail(self, sender, raw):
        try:
            data = json.loads(raw)
            to, body = data["to"], data["body"]
            if not (isinstance(to,str) and isinstance(body,str) and 0<len(body.strip())<=400
                    and set(data)=={"to","body"} and not any(0xd800<=ord(c)<=0xdfff for c in body)):
                raise ValueError
        except (TypeError, ValueError, KeyError, RecursionError):
            return {"error":"收件人或内容无效。"}
        targets = [k for k in self.peers if k!=sender and to in ("all",k)]
        with self.lock:
            if not targets or self.sent[sender]>=3:
                return {"error":"收件人不存在或已达到每人三封的限制。"}
            item = dict(sender=sender,to=to,body=clean_output(body,self.secret,400),batch=self.key)
            if self.board:
                self.board.communication("mail",item)
            for k in targets:
                self.inbox[k].append(item)
            if self.nodes[sender]:
                self.nodes[sender].setdefault("letters",[]).append(item)
            self.sent[sender]+=1
        return {"queued":targets}

    def messages(self, peer):
        with self.lock:
            return list(self.inbox[peer])

    def reconsider(self, peer, summary):
        with self.lock:
            if self.alert is not None:
                return
            self.alert = dict(sender=peer,body=clean_output(summary,self.secret,500),batch=self.key)
        if self.board:
            self.board.communication("alert",self.alert)
        if self.wake(self.alert):
            self.paused.set()
        if self.board:
            self.board.communication("verdict",dict(batch=self.key,sender=peer,
                body="暂停本批，重新规划" if self.paused.is_set() else "继续同批调查"))
