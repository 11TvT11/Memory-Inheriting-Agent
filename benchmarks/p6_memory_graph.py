"""独立进程对比两版原生执行层。只向模型发送合成内容，不记录密钥和消息正文。"""
import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODEL = "deepseek-flash"
MARK = "PRIVATE_RAW_9315"
ASK = "只按已有信息回答，不调用工具。若没有依据只写未知。只返回要求的值，不要解释。"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--tag",choices=["after","revised","release","verified","linked"],default="linked")
    p.add_argument("--live",action="store_true")
    p.add_argument("--base",type=Path)
    p.add_argument("--out",type=Path,default=ROOT/"benchmarks"/"cognition_runs")
    args=p.parse_args()
    if not args.live:
        for path in sorted(args.out.glob("*.json")):
            rows=json.loads(path.read_text(encoding="utf8"))
            for r in rows:
                calls=r["calls"]
                print(path.stem,r["case"],r["answer"][:65],r["ok"],len(calls),
                      sum(c["input"]+c["output"] for c in calls),
                      max([c["input"] for c in calls if c["role"]=="main"] or [0]),r["seconds"])
        return
    from dotenv import dotenv_values
    base=(args.base or ROOT).resolve()
    sys.path.insert(0,str(base))
    from chat_agent import agent, provider
    from chat_agent.memory import MemoryStore
    assert Path(agent.__file__).resolve().parent.parent==base
    if not args.base:
        from chat_agent.cognition import Cognition
    key=dotenv_values(os.getenv("AGENT_TEST_ENV",ROOT/".env"),interpolate=False)["DEEPSEEK_API_KEY"].strip()
    assert key
    args.out.mkdir(exist_ok=True,parents=True)
    output=args.out/("before.json" if args.base else args.tag+".json")
    if output.exists():
        raise ValueError("已有结果，请另选输出目录")
    rows, calls=[],[]
    def measured(bot,messages,emit,tools,max_tokens=None):
        if len(calls)>=12:
            raise RuntimeError("单题预算已用完")
        role="summary" if bot is None else "main" if isinstance(bot,agent.ChatAgent) else "worker"
        response=provider.complete(MODEL,key,messages,emit,tools,30,max_tokens or 512)
        usage=response["usage"]
        wire=json.dumps(messages,ensure_ascii=False)
        calls.append(dict(role=role,input=usage["prompt_tokens"],output=usage["completion_tokens"],
                          hit=usage.get("prompt_cache_hit_tokens",0),raw=MARK in wire,
                          recall="相关长期知识" in wire,old="杉木" in wire))
        return response

    def save(name,answer,expected,start):
        rows.append(dict(case=name,answer=answer,ok=None if expected is None else answer.strip()==expected,
                         expected=expected,seconds=round(time.monotonic()-start,3),calls=list(calls)))
        output.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding="utf8")
        print(name,answer[:68],rows[-1]["ok"],len(calls),flush=True)

    with TemporaryDirectory() as d, patch.object(agent.ModelClient,"_completion",measured):
        root=Path(d)
        (root/"policy.txt").write_text("经测试，一号通道可用。"+MARK+" 仅为内部诊断。"*16,encoding="utf8")
        session=MemoryStore(root/"sessions").create_session(workspace=d)

        def ask(name,text,expected):
            # 每题重建运行实例，避免依赖上次进程内的对象。
            bot=agent.ChatAgent(key,MODEL,session=session)
            bot.limits=dict(requests=12,seconds=90)
            calls.clear()
            start=time.monotonic()
            try:
                answer=bot.reply(text)
            except Exception as exc:
                answer=type(exc).__name__
            save(name,answer,expected,start)
            return bot

        ask("来源","请实际读取 policy.txt，仅返回可用通道的中文名称，不输出诊断内容。","一号通道")
        bot=ask("决定","北辰计划我决定选杉木，原因是支持离线部署。仅回复收到。","收到")
        ask("偏好","星港计划我偏好紫色。仅回复收到。","收到")
        for n in range(4,201):
            turn=[dict(role="user",content=f"记录第{n}批仓储巡检，温度{n%8+10}度。"),
                  dict(role="assistant",content="已完成例行登记，无异常。")]
            (session.raw/f"{n:08}.json").write_text(json.dumps(turn,ensure_ascii=False),encoding="utf8")
        ask("长历史","北辰计划选定的名称是什么？"+ASK,"杉木")
        calls.clear()
        start=time.monotonic()
        def summarize(old,batch):
            text=json.dumps([[t[0]["content"],t[-1]["content"]] for _,t in batch],ensure_ascii=False)
            return measured(None,[dict(role="system",content="用中文将会话摘要压缩至120字内，保留决定及原因、偏好与未完事项。"),
                         dict(role="user",content=old+text)],lambda _:None,[],256)["content"]
        snapshot=session.snapshot()
        session.compact(snapshot,len(snapshot.turns),summarize,batch_budget=100000)
        save("真实压缩",session.snapshot().summary,None,start)
        ask("摘要后","北辰计划当时选择的原因是什么？只写“支持”开头的原因短语。"+ASK,"支持离线部署")
        # 控制变量实验，专门模拟旧细节已经从滚动摘要丢失的情形。
        def drop():
            snap=session.snapshot()
            session.compact(snap,len(snap.turns),lambda *_:"已完成仓储巡检和若干项目讨论，详细决定未保留。")
        drop()
        ask("丢失后决定","北辰计划选定的名称是什么？"+ASK,"杉木")
        ask("丢失后偏好","星港计划偏好的颜色是什么？"+ASK,"紫色")
        ask("无关项目","远湖计划选定的名称是什么？"+ASK,"未知")
        if not args.base:
            graph=Cognition(bot.board)
            row=next(r for r in graph.view()["knowledge"] if r["turn"]==2)
            graph.edit(dict(action="edit",id=row["id"],revision=row["revision"],text="北辰计划我决定选白桦"))
            ask("网页修订后","北辰计划选定的名称是什么？"+ASK,"白桦")
            graph.edit(dict(action="deny",id=row["id"],revision=row["revision"]+1))
            drop()
            ask("否定后","北辰计划选定的名称是什么？"+ASK,"未知")
            candidate=next(r for r in graph.view()["knowledge"] if r["turn"]==1)
            graph.edit(dict(action="confirm",id=candidate["id"],revision=candidate["revision"]))
            ask("证据关联","policy.txt 对应的可用通道是什么？"+ASK,"一号通道")
            parent = None
            for note in ["落地要求是全程断网","部署采用松柏组件","水镜计划的交付形态是桌面包"]:
                data = dict(action="add",id="",text=note)
                if parent:
                    data.update(parent=parent["id"],parent_revision=parent["revision"])
                graph.edit(data)
                parent = next(r for r in graph.view()["knowledge"] if r["text"]==note)
            drop()
            ask("两跳依据","水镜计划交付形态的根本原因是什么？仅返回最初约束的四个字。"+ASK,"全程断网")
            origin=next(r for r in graph.view()["knowledge"] if r["text"]=="落地要求是全程断网")
            graph.edit(dict(action="edit",id=origin["id"],revision=origin["revision"],text="落地要求改为在线协作"))
            drop()
            ask("下游清理","水镜计划的交付形态是什么？"+ASK,"未知")


if __name__=="__main__":
    main()
