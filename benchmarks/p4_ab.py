"""P4 真机对照。只使用临时工作区和合成归档，默认离线预览。"""
import argparse
import io
import json
import sys
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread, Lock, local
from time import monotonic, sleep
from unittest.mock import patch
from urllib.request import urlopen
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
BASE = "0b1986af2ea8c6dc3efa03518e9d161ee56b51d2"


def stress(version,case,path,live):
    from chat_agent import agent, provider
    from chat_agent.web import WebServer, MemoryStore
    from long_context import seed, dump
    with TemporaryDirectory(dir=ROOT) as folder:
        base = Path(folder)
        store = MemoryStore(base/"memory")
        sessions = []
        for i in range(3 if case=="concurrent" else 1):
            workspace = base/f"demo{i}"
            workspace.mkdir()
            session = store.create_session(workspace=str(workspace))
            session.raw.mkdir(exist_ok=True)
            seed(session,"history")
            names = ["alpha.txt","beta.txt","gamma.txt"] if case=="batch" else ["notes.txt"]
            markers = [f"BATCH-{i+1}{j+4}71" for j in range(len(names))]
            for name,code in zip(names,markers):
                (workspace/name).write_text("唯一批号 "+code,encoding="utf8")
            sessions.append((session.id,names,markers))
        if not live:
            print(version,case,len(sessions),"x 200")
            return
        key = dotenv_values(ROOT/".env",interpolate=False)["DEEPSEEK_API_KEY"].strip()
        if not key:
            raise RuntimeError("未配置测试密钥")
        server = WebServer(0,store,key,"deepseek-flash")
        Thread(target=server.serve_forever,daemon=True).start()
        gate = Lock()
        rows = []
        inflight = peak = requests = 0
        original = agent.complete
        execute = agent.ExecutionAgent._run_tool
        role = local()
        main_completion = agent.ChatAgent._completion

        def decision_call(bot,*args,**kwargs):
            # 派遣额度耗尽后主请求不带工具定义，不能根据工具列表识别角色。
            role.main = True
            try:
                return main_completion(bot,*args,**kwargs)
            finally:
                role.main = False

        def request(req,**kw):
            nonlocal requests
            with gate:
                requests+=1
                if requests>42 or req.full_url!="https://api.deepseek.com/chat/completions":
                    raise RuntimeError("测试请求超限")
            payload = json.loads(req.data)
            payload.update(temperature=0)
            payload.setdefault("max_tokens",500)
            req.data = dump(payload).replace(str(base).replace("\\","\\\\"),"C:/demo").encode()
            return urlopen(req,**kw)

        def complete(model,secret,messages,emit,tools,limit,max_tokens=None):
            nonlocal inflight,peak
            with gate:
                inflight+=1
                peak=max(peak,inflight)
            started=monotonic()
            try:
                result=original(model,secret,messages,emit,tools,limit,max_tokens)
                usage=result["usage"]
                with gate:
                    rows.append(dict(seconds=round(monotonic()-started,3),
                        kind="main" if getattr(role,"main",False) else "worker",inp=usage["prompt_tokens"],
                        out=usage["completion_tokens"],cached=usage.get("prompt_cache_hit_tokens",0),
                        calls=[c["function"]["name"] for c in result.get("tool_calls",[])]))
                return result
            finally:
                with gate:
                    inflight-=1

        def safe(worker,call,*args,**kwargs):
            fn=call["function"]
            if fn["name"]=="read_local_file" and json.loads(fn["arguments"]).get("path") in sessions[0][1]:
                return execute(worker,call,*args,**kwargs)
            return {"error":"仅允许读取指定合成文件。"}

        def ask(item):
            sid,names,expected=item
            text="只读核对工作区的"+"、".join(names)+"。"+("三个文件相互独立，可同时派遣三个只读任务。" if case=="batch" else "")
            text+="按文件顺序仅输出当前文件中的批号，不要解释。"
            started=monotonic()
            retries=0
            while monotonic()-started<180:
                client=HTTPConnection("127.0.0.1",server.server_port,timeout=180)
                try:
                    client.request("POST",f"/api/sessions/{sid}/chat",json.dumps(dict(text=text)).encode(),
                        {"Origin":server.origin,"Content-Type":"application/json","X-Agent-Token":server.token})
                    res=client.getresponse()
                    lines=res.read().splitlines()
                    if res.status!=409:
                        break
                finally:
                    client.close()
                retries+=1
                sleep(.2)
            last=json.loads(lines[-1])
            answer=last.get("text","")
            positions=[answer.find(x) for x in expected]
            ordered=min(positions)>=0 and positions==sorted(positions)
            return dict(session=sid,expected=expected,ordered=ordered,answer=answer.replace(key,"[隐藏]"),
                        seconds=round(monotonic()-started,3),retries=retries,state=last.get("type"))
        try:
            with patch.object(agent,"complete",complete),patch.object(provider,"urlopen",request), \
                    patch.object(agent.ChatAgent,"_completion",decision_call), \
                    patch.object(agent.ExecutionAgent,"_run_tool",safe), \
                    patch.object(agent,"_system_prompt",return_value=agent._system_prompt("C:/demo")), \
                    patch.object(agent,"_input_budget",return_value=1000000):
                start=monotonic()
                with ThreadPoolExecutor(max_workers=3) as pool:
                    results=list(pool.map(ask,sessions))
                record=dict(version=version,case=case,seconds=round(monotonic()-start,3),results=results,
                    overlap=peak,peak=max([c["inp"] for c in rows if c["kind"]=="main"] or [0]),
                    total=sum(c["inp"]+c["out"] for c in rows),calls=rows)
                path.write_text(dump(record),encoding="utf8")
                print(version,case,record["seconds"],record["total"],peak,[x["ordered"] for x in results],flush=True)
        finally:
            server.shutdown()
            server.server_close()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("version",choices=["base","p4"])
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--rep",type=int,default=1)
    cases=["history","mixed","concurrent","batch"]
    parser.add_argument("--cases",nargs="+",choices=cases,default=cases)
    args=parser.parse_args()
    with TemporaryDirectory(dir=ROOT) as tmp:
        if args.version=="base":
            archive=subprocess.check_output(["git","archive","--format=zip",BASE,"chat_agent"])
            with zipfile.ZipFile(io.BytesIO(archive)) as files:
                files.extractall(tmp)
            sys.path.insert(0,tmp)
            import chat_agent
            assert Path(chat_agent.__file__).resolve().parent.parent==Path(tmp).resolve()
        from decision_ab import run
        for case in args.cases:
            path=ROOT/"benchmarks"/f"p4_{args.version}_{case}_{args.rep}.json"
            if args.live and path.exists():
                raise FileExistsError(path)
            if case in ("batch","concurrent"):
                stress(args.version,case,path,args.live)
            else:
                run(case,"new",args.live,path,args.rep)


if __name__=="__main__":
    main()
