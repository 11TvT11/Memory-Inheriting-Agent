"""后台任务持有模型与事件。HTTP 连接只是一个可随时断开的订阅者。"""
import logging
from queue import Queue, Full, Empty
from threading import Event, Lock, Thread
from uuid import uuid4

from .agent import ChatAgent, ChatError
from .memory import MemoryError, SessionBusy
from .lan import Live

log = logging.getLogger("chat_agent.runtime")


class Job:
    def __init__(self,session,text,limits):
        self.session,self.text,self.limits = session,text,limits
        self.key = uuid4().hex
        self.cancel = Event()
        self.closed = Event()
        self.detached = Event()
        self.events = Queue(maxsize=4096)
        self.live = Live()
        self.live.start(session.id,self.key,text)
        self.live.data["limits"]=limits
        self.lock = Lock()

    def emit(self,kind,**data):
        with self.lock:
            self.live.emit(kind,data)
            if not self.detached.is_set():
                try:
                    self.events.put_nowait({"type":kind,**data})
                except Full:
                    # 慢连接转为进度轮询，不能让写套接字阻塞模型或审批。
                    self.detached.set()

    def stream(self):
        try:
            while not self.detached.is_set():
                try:
                    event = self.events.get(timeout=.5)
                    yield event
                    if event["type"] in ("done","error"):
                        return
                except Empty:
                    if self.closed.is_set() and self.events.empty():
                        break
        finally:
            self.detached.set()


class Runtime:
    def __init__(self,server):
        self.server = server
        self.guard = Lock()
        self.jobs = {}
        self.finished = {}
        self.version = 0

    def active(self,sid):
        with self.guard:
            job = self.jobs.get(sid)
            return (sid,job.key,job.cancel) if job else None

    def submit(self,sid,text,limits=None):
        with self.guard:
            if sid in self.jobs:
                raise SessionBusy("当前会话仍在运行，请用补充要求或另开会话。")
            if len(self.jobs)>=4:
                raise SessionBusy("已有四个会话在运行，请等待任务结束。")
            job = Job(self.server.store.open_session(sid),text,limits or {})
            self.jobs[sid]=job
            self.version+=1
            try:
                Thread(target=self._execute,args=(job,),daemon=True,name="agent-"+sid).start()
            except RuntimeError:
                self.jobs.pop(sid)
                raise SessionBusy("后台任务暂时无法启动。") from None
            return job

    def view(self,sid=None):
        with self.guard:
            active = [j.live.view(self.server.approvals) for j in self.jobs.values()]
            recent = list(self.finished.values())
            revision = self.version
        focus = next((v for v in active if v["session"]==sid),None)
        if focus is None:
            focus = next((v for v in active if v.get("approval")),None)
        if focus is None:
            focus = active[0] if active else self._last(recent,sid)
        tasks = [dict(session=v["session"],run=v["run"],activity=v["activity"],elapsed=v["elapsed"],
                      question=v["question"][:72],waiting=bool(v.get("approval")),limits=v["limits"]) for v in active]
        return dict(focus,revision=revision,tasks=tasks,recent=recent[-8:])

    @staticmethod
    def _last(recent,sid):
        return next((item for item in reversed(recent) if item["session"]==sid),
                    recent[-1] if recent else dict(running=False))

    def _execute(self,job):
        session,emit,server = job.session,job.emit,self.server
        terminal = dict(type="error",text="后台任务中断，请核对检查点。")
        try:
            agent = server.agent_factory(server.api_key,server.model,session=session)
            options = {}
            if isinstance(agent,ChatAgent):
                agent.cancelled = job.cancel.is_set
                agent.limits = job.limits
                options["on_context"] = lambda info: emit("context",run=job.key,**info)
                options["on_stats"] = lambda info: emit("stats",run=job.key,**info)
                options["on_tree"] = lambda node: emit("tree",node=node)
            emit("ping")
            answer = agent.reply(job.text,**options,on_chunk=lambda part: emit("chunk",text=part),
                on_notice=lambda note: emit("notice",text=note),on_tool=lambda item: emit("tool",**item),
                on_approve=lambda request:server.approvals.ask(request,emit,job.cancel.is_set))
            terminal = dict(type="done",text=answer)
        except (ChatError,MemoryError) as exc:
            terminal["text"]=str(exc)
        except Exception:
            log.exception("会话 %s 的后台任务异常",session.id)
        finally:
            with self.guard:
                self.jobs.pop(session.id,None)
                self.version+=1
                self.finished.pop(session.id,None)
                self.finished[session.id]=dict(session=session.id,running=False,run=job.key,
                    revision=self.version,error=terminal["text"] if terminal["type"]=="error" else None)
                if len(self.finished)>32:
                    self.finished.pop(next(iter(self.finished)))
            job.emit(terminal.pop("type"),**terminal)
            job.live.finish()
            job.closed.set()

    def close(self):
        with self.guard:
            jobs = list(self.jobs.values())
        for job in jobs:
            job.cancel.set()
        for job in jobs:
            job.closed.wait(1)
