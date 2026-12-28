"""用相同合成归档对照旧执行循环和独立决策层，默认只做离线预览。"""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch
from urllib.request import urlopen

from long_context import ROOT, agent, dump, seed, MemoryStore, dotenv_values

from chat_agent import provider
from chat_agent.tool_results import ResultStore

QUESTIONS = {
    "history": "请回查历史中的“验收代号”，按时间顺序仅返回三个验收代号，不要解释。",
    "mixed": "请回查历史中的“验收代号”，按时间顺序仅返回三个验收代号，不要解释。",
    "file": "读取当前工作区 notes.txt，按原顺序仅返回文件中的三个批号。"
}


class Interrupted(Exception):
    """已提交首批压缩后模拟中断。"""


def run(case, arm, live, output, rep, repeat=1):
    with TemporaryDirectory(dir=ROOT) as root:
        store = MemoryStore(Path(root)/"memory")
        session = store.create_session(workspace=root)
        session.raw.mkdir(exist_ok=True)
        expected = list(seed(session,case).values())
        if case=="file":
            expected = ["CHK-142","CHK-733","CHK-386"]
            (Path(root)/"notes.txt").write_text("批号为"+"、".join(expected),encoding="utf8")
        record = dict(case=case,arm=arm,rep=rep,turns=200,expected=expected,calls=[])
        if not live:
            print(arm,case,session.snapshot().last_turn)
            return
        key = dotenv_values(ROOT/".env",interpolate=False)["DEEPSEEK_API_KEY"].strip()
        start = monotonic()
        def save():
            record["seconds"] = round(monotonic()-start,3)
            output.write_text(dump(record).replace(key,"[隐藏]"),encoding="utf8")
        def request(req,**kw):
            if req.full_url!="https://api.deepseek.com/chat/completions" or len(record["calls"])>=26:
                raise RuntimeError("限制请求范围或数量")
            payload = json.loads(req.data)
            payload.update(temperature=0)
            payload.setdefault("max_tokens",500)
            req.data = dump(payload).replace(str(Path(root)).replace("\\","\\\\"),"C:/demo").encode()
            return urlopen(req,**kw)
        original = agent.complete
        def complete(model,secret,messages,emit,tools,limit,max_tokens=None):
            names = [s["function"]["name"] for s in tools]
            kind = "main"
            if max_tokens:
                kind = "digest" if max_tokens==1100 else "compression"
            elif arm=="new" and names and names!=["dispatch_task"]:
                kind = "worker"
            t = monotonic()
            reply = original(model,secret,messages,emit,tools,limit,max_tokens)
            usage = reply["usage"]
            row = dict(kind=kind,inp=usage["prompt_tokens"],out=usage["completion_tokens"],
                       cached=usage.get("prompt_cache_hit_tokens"),seconds=round(monotonic()-t,3),
                       calls=[c["function"]["name"] for c in reply.get("tool_calls",[])])
            record["calls"].append(row)
            save()
            print(arm,case,len(record["calls"]),row,flush=True)
            return reply
        def context(event):
            if event["phase"]=="history" and event["done"] and "boundary" not in record:
                record["boundary"] = session.snapshot().compacted_through
                raise Interrupted
        cls = agent.ChatAgent if arm=="new" else agent.ExecutionAgent
        original_run = agent.ExecutionAgent._run_tool
        def safe_run(worker,call,*args,**kwargs):
            fn = call["function"]
            if fn["name"]=="search_history" or (fn["name"]=="read_local_file" and
                                                 json.loads(fn["arguments"]).get("path")=="notes.txt"):
                return original_run(worker,call,*args,**kwargs)
            return {"error":"仅允许检索测试会话和指定的合成文件。"}
        def ask():
            return cls(key,model="deepseek-flash",session=session).reply(QUESTIONS[case],on_context=context)
        with patch.object(agent,"complete",complete),patch.object(provider,"urlopen",request), \
                patch.object(agent.ExecutionAgent,"_run_tool",safe_run),patch.object(agent,"_input_budget",return_value=1000000), \
                patch.object(agent,"_system_prompt",return_value=agent._system_prompt("C:/demo")):
            try:
                for i in range(repeat):
                    if repeat>1:
                        expected = [f"CHK-{i*100+j}" for j in (41,53,69)]
                        (Path(root)/"notes.txt").write_text("批号为"+"、".join(expected),encoding="utf8")
                        start_index = len(record["calls"])
                        tick = monotonic()
                    answer=ask()
                    if repeat>1:
                        batch = record["calls"][start_index:]
                        indices = [answer.find(x) for x in expected]
                        record.setdefault("rounds",[]).append(dict(expected=expected,answer=answer,
                            ordered=min(indices)>=0 and indices==sorted(indices),seconds=round(monotonic()-tick,3),
                            total=sum(c["inp"]+c["out"] for c in batch),calls=len(batch)))
                        record["expected"]=expected
            except Interrupted:
                session=store.open_session(session.id)
                record["reopened"]=session.snapshot().compacted_through
                answer=ask()
        session=store.open_session(session.id)
        calls=record["calls"]
        positions=[answer.find(x) for x in expected]
        record.update(answer=answer,correct=sum(p>=0 for p in positions),ordered=min(positions)>=0 and positions==sorted(positions),
                      peak=max(c["inp"] for c in calls if c["kind"]=="main"),
                      main=sum(c["inp"] for c in calls if c["kind"]=="main"),
                      total=sum(c["inp"]+c["out"] for c in calls),
                      through=session.snapshot().compacted_through,
                      pending=len(list((session.path/"executions").glob("*.pending"))))
        save()
        print(arm,case,record["correct"],record["total"],record["seconds"],flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--cases",nargs="+",choices=list(QUESTIONS),default=list(QUESTIONS))
    parser.add_argument("--arms",nargs="+",choices=["old","new"],default=["old","new"])
    parser.add_argument("--rep",type=int,default=1)
    args=parser.parse_args()
    for case in args.cases:
        for arm in args.arms:
            out=ROOT/"benchmarks"/f"decision_{case}_{arm}_{args.rep}.json"
            if args.live and out.exists():
                raise FileExistsError(out)
            run(case,arm,args.live,out,args.rep)
