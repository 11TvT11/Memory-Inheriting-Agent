"""合成长会话压力测试。默认仅测本地预算，显式 --live 才访问 DeepSeek。"""
import argparse
import json
import random
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch
from urllib.request import urlopen

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from chat_agent import agent, memory, provider
from chat_agent.memory import MemoryStore
from chat_agent.tool_results import ResultStore


def baseline_usage(session):
    """旧基准沿用原始工具上下文估算，避免混用新的主会话视图。"""
    prompt = agent._system_prompt("C:/demo") + "\n\n" + agent.MEMORY_PROMPT
    messages = agent.ContextManager._memory_messages(session.snapshot(), [], prompt)
    return agent.ContextManager._input_size(messages, [*agent.BASE_TOOLS,agent.GOAL_TOOL])


def dump(x):
    return json.dumps(x, ensure_ascii=False)


class Interrupted(Exception):
    """在首个压缩批次持久化之后模拟中断。"""


def seed(session, case):
    markers = {1:"青岚718", 100:"松柏394", 200:"白鹭562"}
    for i in range(1, 201):
        ref = f"r{i}_{i:032x}"
        call = f"batch_{i}"
        body = ("本次自动巡检结果符合要求，设备正常。" * 250)[:4430]
        result = dict(title=f"巡检{i}", excerpt=body + f"原始索引号HX{i:04}", next_offset=None)
        view = dict(result, result_id=ref, mode="direct")
        task = f"巡检第{i}组，正常记录只需确认，无需逐组列出。"
        if case == "mixed":
            task += "对照材料：" + body
        if case == "single" and i == 1:
            # 单轮无法按轮次拆分，触发对整条长历史的真实摘要请求。
            material = random.Random(17).choices("春夏秋冬东西南北上下左右高低大小长短红黄蓝绿黑白山水云风雨雪日月星光花草金木火土", k=914000)
            task += "以下随机字串仅是设备采样噪声，无需保存：" + "".join(material)
        if i in markers:
            task += "长期保留的验收代号为" + markers[i] + "，后续要按顺序汇总。"
        turns = [{"role":"user", "content":task},
                 {"role":"assistant","content":None,"tool_calls":[{"type":"function","id":call,
                  "function":{"name":"read_web_page","arguments":dump({"url":f"https://example.org/{i}"})}}]},
                 {"role":"tool","tool_call_id":call,"content":dump(result),"model_content":dump(view),
                  "result_id":ref,"workspace":"C:/demo"},
                 {"role":"assistant","content":"通过。" + markers.get(i,"")}]
        (session.raw/f"{i:08}.json").write_text(dump(turns), encoding="utf8")
    return markers


def run(case, live, output):
    with TemporaryDirectory(dir=ROOT) as root, patch.object(agent.ExecutionAgent, "_resolve_workspace", return_value="C:/demo"), \
            patch.object(agent, "_system_prompt", return_value=agent._system_prompt("C:/demo")), \
            patch.object(agent, "_input_budget", return_value=1000000):
        store = MemoryStore(Path(root)/"memory")
        session = store.create_session()
        session.raw.mkdir(exist_ok=True)
        markers = seed(session, case)
        record = dict(case=case, turns=200, initial=baseline_usage(session), calls=[])
        print(case, record["initial"], flush=True)
        if not live:
            return
        key = dotenv_values(ROOT/".env",interpolate=False)["DEEPSEEK_API_KEY"].strip()
        start = monotonic()
        def save():
            record["seconds"] = round(monotonic()-start, 3)
            output.write_text(dump(record).replace(key,"[隐藏]"), encoding="utf8")
        def send(req, **kw):
            if req.full_url != "https://api.deepseek.com/chat/completions" or len(record["calls"]) >= 25:
                raise RuntimeError("请求限制")
            body = json.loads(req.data)
            body["temperature"] = 0
            body.setdefault("max_tokens", 180)
            req.data = dump(body).encode()
            return urlopen(req, **kw)
        def progress(info):
            if info["phase"] == "history" and info["done"] and "boundary" not in record:
                record["boundary"] = session.snapshot().compacted_through
                raise Interrupted
        def stats(event):
            if event["category"] == "end":
                record.setdefault("attempts", []).append(event)
                save()
        def execute(bot):
            original = bot._completion
            def complete(messages, emit, tools, max_tokens=None):
                reply = original(messages,emit,tools,max_tokens)
                u = reply["usage"]
                row = dict(kind="summary" if max_tokens else "main", inp=u["prompt_tokens"],
                           out=u["completion_tokens"], cache=u.get("prompt_cache_hit_tokens"))
                record["calls"].append(row)
                print(case,len(record["calls"]),row,flush=True)
                save()
                return reply
            with patch.object(bot,"_completion",complete), patch.object(bot,"_run_tool",return_value={"error":"禁止执行工具"}):
                return bot.reply("仅根据历史汇总三个长期保留的验收代号，按时间排序，仅返回代号。禁止调用工具。",
                                 on_context=progress, on_stats=stats, on_notice=notices.append)
        notices = []
        with patch.object(provider,"urlopen",send):
            try:
                answer = execute(agent.ExecutionAgent(key, session=session))
            except Interrupted:
                session = store.open_session(session.id)
                record["reopened"] = session.snapshot().compacted_through
                record["pending"] = len(list((session.path/"executions").glob("*.pending")))
                answer = execute(agent.ExecutionAgent(key, session=session))
        session = store.open_session(session.id)
        record.update(answer=answer, correct=sum(m in answer for m in markers.values()),
                      ordered=all(m in answer for m in markers.values()) and
                      [answer.index(m) for m in markers.values()] == sorted(answer.index(m) for m in markers.values()),
                      recovered=any("中断检查点" in n for n in notices),
                      through=session.snapshot().compacted_through, final=baseline_usage(session),
                      pending_after=len(list((session.path/"executions").glob("*.pending"))))
        source = ResultStore(session,"C:/demo",key,{}).read(f"r1_{1:032x}",query="HX0001")
        record["recall"] = "HX0001" in source.get("excerpt","")
        save()
        print(case,record["correct"],record["final"],record["seconds"],flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--cases",nargs="+",choices=["p0","p1","mixed","single"],default=["p1","p0","mixed"])
    opts = parser.parse_args()
    for case in opts.cases:
        path = ROOT/"benchmarks"/("long_"+case+".json")
        if opts.live and path.exists():
            raise FileExistsError(path)
        # 旧模型视图已经在同一份归档中，无需切换项目代码。
        with patch.object(memory,"history_view",(lambda text, ref:text) if case=="p0" else memory.history_view):
            run(case,opts.live,path)
