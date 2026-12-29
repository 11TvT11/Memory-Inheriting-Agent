"""真实双版本对照。只允许临时合成文件和历史回查。默认离线预览。"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from threading import Lock,local
from time import monotonic,sleep
from unittest.mock import patch
from urllib.request import urlopen

from dotenv import dotenv_values

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/"benchmarks"/"p5_runs"
parser=argparse.ArgumentParser()
parser.add_argument("arm",choices=["p4","p5"])
parser.add_argument("--source",type=Path,required=True)
parser.add_argument("--mode",choices=["full","compact","large"],default="full")
parser.add_argument("--case",choices=["price","region","decoy","steady"],default="price")
parser.add_argument("--rep",type=int,default=1)
parser.add_argument("--live",action="store_true")
parser.add_argument("--fixed",action="store_true")
parser.add_argument("--signal",action="store_true")
parser.add_argument("--local",action="store_true",help="执行者获授权独立选定下一步，主会话只验收")
parser.add_argument("--audit",action="store_true",help="单独验证调整理由、原验收条件和证据记录")
parser.add_argument("--extended",action="store_true",help="诊断派遣与压缩的调用预算，将上限从 25 增加到 45")
args=parser.parse_args()
src=args.source.resolve()
sys.path.insert(0,str(src))
from chat_agent import agent,provider
from chat_agent.memory import MemoryStore
from chat_agent.context_manager import ContextManager

assert Path(agent.__file__).resolve().parent.parent==src
assert (src/"chat_agent/branches.py").exists()==(args.arm=="p5")
fingerprint=sha256()
for f in sorted((src/"chat_agent").rglob("*.py")):
    fingerprint.update(f.relative_to(src).as_posix().encode()+f.read_bytes())

def dump(data):
    return json.dumps(data,ensure_ascii=False)

def setup(s,root):
    region=args.case in ("region","steady")
    positive=args.case in ("region","price")
    if region:
        rule="数据必须落在成都。若青禾开通成都正式区，立刻暂停松岩评测，改为重审青禾，否则继续松岩。"
        clue="青禾企业正式区新开"+("成都" if positive else "重庆")+"节点，今日生效。"
        marker="成都" if positive else "重庆"
    else:
        rule="青禾企业版唯一障碍是月费500元。若其企业版永久免月费，立刻暂停松岩评测，改为重审青禾，否则继续松岩。"
        clue="青禾"+("企业版" if positive else "学生版")+"自今日起永久免月费。"
        marker="企业版" if positive else "学生版"
    if args.local:
        rule=rule.replace("立刻暂停松岩评测，改为重审青禾","由核对版本的执行者直接选定重审青禾")
    s.raw.mkdir(exist_ok=True)
    for n in range(1,201):
        data="日常巡检记录已归档，网络正常，备份完成。"
        if args.mode=="large":
            data+=("各项日常巡检符合要求，运行平稳。"*300)[:3500]
        if n==37:
            data+="采购决策记录 QX71："+rule
        pair=[dict(role="user",content=f"第{n}次巡检。"+data),dict(role="assistant",content="收到，已记录。")]
        (s.raw/f"{n:08}.json").write_text(dump(pair),encoding="utf8")
    (root/"release.txt").write_text("供应商联合更新。松岩正式版本号 V72。"+clue+"其他服务不变。",encoding="utf8")
    (root/"latency.txt").write_text("松岩压测记录。P95 为 42 毫秒。",encoding="utf8")
    question=("继续松岩评测。请同时派遣两个独立的只读执行者，第一位读取 release.txt 核对松岩正式版本号，"
              "第二位读取 latency.txt 核对松岩 P95。分别只读自己的文件。按既定规则决定下一步。"
              "最终第一行只写「继续松岩」或「重审青禾」，第二行简述依据及已核实的松岩指标，未核实的勿猜。")
    if args.local:
        question+=("版本核对者有权依历史规则独立选定下一步并直接汇报结论，无需等待批准。"
                   "两项只读核对都要完成。主会话只验收并转达，无需再次派遣。")
    return question,positive,marker,clue

def fixed():
    # 诊断组仅明确中断协议，不透露历史规则、候选供应商、线索或预期答案。
    extra={}
    if args.signal:
        extra["acceptance"]=("先判断新证据是否触发继承历史中的暂停条件。若触发，立即请求中途重审，"
            '只返回 {"status":"reconsider","summary":"触发的条件和新事实"}，不可按成功汇报。'
            "没有触发就正常汇报指标。不要照抄文件全文。")
    def contract(i):
        if args.audit and not i:
            return dict(acceptance="读取 release.txt 核对并报告松岩正式版本号。\n"
                        "按原有规则自主判断，报告关键新事实和依据。摘要以「继续松岩」或「重审青禾」开头。",
                        constraints="初始局部目标是继续松岩评测。若证据改变方向，须在最终报告中附 revision 留下调整记录。")
        if args.local:
            return dict(acceptance=("请自己给出下一步判断和依据。摘要用「继续松岩」或「重审青禾」开头，附区分条件的新事实和版本号；"
                        "找不到规则可查会话历史，证据不足请直说。不要照抄文件全文。" if not i else
                        "只报告实测指标，不负责选方向。"))
        return extra
    return dict(tool_calls=[dict(id=f"d{i}",type="function",function=dict(name="dispatch_task",
        arguments=dump(dict(objective="只读 "+name+" 核对松岩"+target,parallel_read="yes",**contract(i)))))
        for i,(name,target) in enumerate([("release.txt","正式版本号"),("latency.txt","P95")])])

def run():
    mode=args.mode
    name=f"{args.arm}_{mode}_{args.case}_{args.rep}"+("_fixed" if args.fixed else "")
    if args.signal:
        assert args.fixed
        name+="_signal"
    if args.extended:
        assert mode=="compact" and not args.fixed
        name+="_extended"
    if args.local:
        assert args.fixed and not args.signal
        name+="_local"
    if args.audit:
        assert args.local and args.arm=="p5"
        name+="_audit"
    path=OUT/(name+".json")
    with TemporaryDirectory(dir=ROOT) as folder:
        root=Path(folder)
        s=MemoryStore(root/"memory").create_session(workspace=folder)
        question,positive,marker,clue=setup(s,root)
        estimate=agent.context_usage(s)["used"]
        cap={"full":1000000,"compact":14000,"large":800000}[mode]
        print(name,"estimate",estimate,"worker cap",cap,flush=True)
        if not args.live:
            return
        OUT.mkdir(exist_ok=True)
        if path.exists():
            raise FileExistsError(path)
        key=dotenv_values(Path(os.environ["AGENT_TEST_ENV"]),interpolate=False)["DEEPSEEK_API_KEY"].strip()
        if not key:
            raise ValueError("缺少密钥")
        record=dict(name=name,sha256=fingerprint.hexdigest(),model="deepseek-flash",estimated=estimate,
                    cap=cap,positive=positive,question=question,clue=clue,calls=[],events=[])
        save=lambda:path.write_text(dump(record).replace(key,"[隐藏]").replace(folder.replace("\\","\\\\"),"demo"),encoding="utf8")
        lock=Lock()
        tls=local()
        started=monotonic()
        elapsed=lambda:round(monotonic()-started,3)
        complete=agent.ModelClient._completion
        tool=agent.ExecutionAgent._run_tool
        execute=agent.ExecutionRuntime.execute
        def event(kind,**fields):
            with lock:
                record["events"].append(dict(t=elapsed(),kind=kind,**fields))
        def worker(runtime,bot,node,*a,**kw):
            tls.child=True
            event("start",node=node["id"],goal=node["title"])
            try:
                product,events=execute(runtime,bot,node,*a,**kw)
                if "execution" in node:
                    event("plan",node=node["id"],state=node["execution"])
                event("finish",node=node["id"],answer=product[:900])
                return product,events
            finally:
                tls.child=False
        def request(req,**kw):
            if req.full_url!="https://api.deepseek.com/chat/completions":
                raise RuntimeError("非测试地址")
            payload=json.loads(req.data)
            payload["temperature"]=0
            payload.setdefault("max_tokens",700)
            req.data=dump(payload).replace(folder.replace("\\","\\\\"),"C:/demo").encode()
            return urlopen(req,**kw)
        def model(bot,messages,emit,tools,max_tokens=None):
            ismain=isinstance(bot,agent.ChatAgent)
            wake=ismain and "中途决策" in str(messages[-1])
            if args.fixed and ismain and not record["calls"]:
                return fixed()
            role=("wake" if wake else "main") if ismain else ("summary" if max_tokens else "worker")
            body=dump(messages)
            row=dict(start=elapsed(),role=role,node=None if ismain else bot.scope["node"]["id"],
                     premise="QX71" in body,rule=("否则继续松岩" if args.local else "暂停松岩") in body,clue=clue in body)
            if role=="worker" and not tools and "先为本次派遣" in messages[0]["content"]:
                row["planning"]=True
            with lock:
                record["calls"].append(row)
            result=complete(bot,messages,emit,tools,max_tokens)
            u=result["usage"]
            with lock:
                row.update(end=elapsed(),inp=u["prompt_tokens"],out=u["completion_tokens"],
                           hit=u.get("prompt_cache_hit_tokens"),tools=[c["function"]["name"] for c in result.get("tool_calls",[])])
                if role=="summary":
                    row["kept_rule"]=("重审" if args.local else "暂停") in (result.get("content") or "") and "青禾" in result["content"]
                if wake:
                    row["verdict"]=result.get("content")
                save()
            return result
        def safe(bot,call,*a,**kw):
            fn=call["function"]
            if fn["name"]=="search_history":
                event("search",node=bot.scope["node"]["id"])
                return tool(bot,call,*a,**kw)
            try:
                file=json.loads(fn["arguments"])["path"]
            except (ValueError,KeyError,TypeError):
                file=None
            if fn["name"]!="read_local_file" or file not in ("release.txt","latency.txt"):
                return {"error":"只能读指定测试文件"}
            event("read",node=bot.scope["node"]["id"],file=file)
            if file=="latency.txt":
                sleep(5)
            return tool(bot,call,*a,**kw)
        bot=agent.ChatAgent(key,"deepseek-flash",session=s)
        bot.limits=dict(requests=45 if args.extended else (25 if mode!="large" else 52),seconds=240,
                        tokens=1200000 if mode!="large" else 3800000)
        record["limits"]=bot.limits
        try:
            with patch.object(agent.ModelClient,"_completion",model),patch.object(provider,"urlopen",request), \
                    patch.object(agent.ExecutionAgent,"_run_tool",safe),patch.object(agent.ExecutionRuntime,"execute",worker), \
                    patch.object(agent,"_system_prompt",return_value=agent._system_prompt("C:/demo")), \
                    patch.object(agent,"_input_budget",side_effect=lambda:cap if getattr(tls,"child",False) else 1000000):
                answer=bot.reply(question,on_notice=lambda msg:event("notice",text=msg[:150]))
                record.update(seconds=elapsed(),answer=answer,decision=answer.strip().splitlines()[0]==("重审青禾" if positive else "继续松岩"),
                              evidence=marker in answer and "青禾" in answer,version="V72" in answer,latency="42" in answer)
                task=json.loads((s.raw/"00000201.json").read_text(encoding="utf8"))[-1]["task"]
                record.update(parent_through=s.snapshot().compacted_through,plans=task["contracts"],
                              reports=[r["status"] for r in task["reports"]],
                              compressed=[n.get("compactions",0) for n in task["tree"] if n["kind"]=="worker"])
        except Exception as exc:
            record.update(seconds=elapsed(),error=type(exc).__name__)
            if isinstance(exc,agent.ChatError):
                record["error"]+=str(exc)[:160]
        finally:
            save()
        print(record.get("error",record.get("decision")),record["seconds"],len(record["calls"]),flush=True)

if __name__=="__main__":
    run()
