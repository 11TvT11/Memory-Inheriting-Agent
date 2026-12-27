"""真实 DeepSeek 分流对照测试。仅使用合成材料，不执行模型建议的外部操作。"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch
from urllib.request import urlopen

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from chat_agent import agent, provider
from chat_agent.memory import MemoryStore, estimate_tokens
from chat_agent.result_router import ResultRouter, route

DUMP = lambda obj: json.dumps(obj, ensure_ascii=False)
URL = "https://example.org/demo"
PREFIX = "仅根据已返回的测试材料回答。无需联网或重新执行工具，可按需回查。只输出一个 JSON 对象，无说明。"


def samples():
    yield ("small", "read_local_file", {"path": "notes.md"},
           {"path": "notes.md", "content": "开关=blue；批号=HZ912；阈值=37；生效日=2026-05-08。"},
           [("返回开关、批号、阈值、生效日，键名 color,batch,limit,date。",
             dict(color="blue", batch="HZ912", limit=37, date="2026-05-08"))])
    lines = [f"记录{i:02}，此行为常规巡检，线路正常，不需要处理。" for i in range(58)]
    lines[30] = "记录30，正式复核结论：验收编号 PT-903，状态延期，责任人李宁，复查日期 2026-08-19。"
    yield ("page", "read_web_page", {"url": URL},
           {"requested_url": URL, "title": "验收纪要", "excerpt": "\n".join(lines), "next_offset": None},
           [("从正式复核结论提取验收编号、状态、责任人、复查日期，键名 id,status,owner,date。",
             dict(id="PT-903", status="延期", owner="李宁", date="2026-08-19"))])
    yield ("longpage", "read_web_page", {"url": URL},
           {"requested_url": URL, "title": "验收纪要", "excerpt": "\n".join(lines[:30]*4 + lines + lines[31:]*4),
            "next_offset": None},
           [("从正式复核结论提取验收编号、状态、责任人、复查日期，键名 id,status,owner,date。",
             dict(id="PT-903", status="延期", owner="李宁", date="2026-08-19"))])
    logs = [f"阶段{i:02} 已完成，检查校验信息一致，所有常规检查均已通过。" for i in range(68)]
    logs[23] = "FAIL: test_rounding (test_money.InvoiceTests)\nFile invoice.py, line 274\nAssertionError: expected 901, got 899"
    yield ("log", "run_project_tests", {}, {"status": "failed", "returncode": 1,
           "output": "\n".join(logs) + "\nFAILED (failures=1)", "truncated": False},
           [("从唯一失败用例提取函数名、文件行号、期望值和实际值，键名 test,line,expected,actual。",
             dict(test="test_rounding", line=274, expected=901, actual=899))])
    for name, count, pad in [("nested", 26, 0), ("table", 94, 0), ("split", 100, 138)]:
        rows = []
        for i in range(count):
            score = 300 + i * 17 % 501
            if i == count - 4:
                score = 968
            elif i == 8:
                score = 962
            elif i == 14:
                score = 997
            note = ("反复核对原始记录确认该项计分真实有效并保留原始依据" * 6)[:pad]
            rows.append([f"R{i:03}", "南" if i % 2 else "北", "取消" if i in (14, 19) else "有效",
                         score, 1000 + (37*i) % 999, f"B{(89*i+27)%1000:03}", note])
        data = dict(source_url=URL, section="players", csv_path="exports/demo.csv",
                    columns=["编号","区域","状态","积分","校验值","批号","备注"],
                    rows=rows, row_count=count, preview_truncated=False)
        winner = rows[count-4]
        qa = [("只看状态有效的记录，返回最高积分的编号、最高分、第二名编号和两者分差，键名 id,score,second,gap。",
               dict(id=winner[0],score=968,second="R008",gap=6))]
        if name == "table":
            qa.extend([("继续，刚才第一名的区域、校验值、批号和状态是什么？键名 region,check,batch,state。",
                        dict(region=winner[1], check=winner[4],batch=winner[5],state=winner[2])),
                       ("再核对 R037 和 R058 的校验值与批号。键名 check37,batch37,check58,batch58。",
                        dict(check37=rows[37][4],batch37=rows[37][5],check58=rows[58][4],batch58=rows[58][5]))])
        yield name, "extract_web_table", {"url": URL, "preview_rows": count}, data, qa


def score(answer, expected):
    match = re.search(r"\{[^{}]*\}", answer)
    try:
        parsed = json.loads(match.group()) if match else {}
    except ValueError:
        parsed = {}
    return sum(str(parsed.get(k)).strip() == str(v) for k, v in expected.items())


def candidate(data):
    """仅在基准中试用：完整表的常量列单独保存，行数据与其他字段保持原样。"""
    rows = data.get("rows")
    if not rows or data.get("preview_truncated") or any(len(row) != len(data["columns"]) for row in rows):
        return data
    keep = [i for i, col in enumerate(zip(*rows)) if len(set(col)) > 1]
    constants = {name: rows[0][i] for i, name in enumerate(data["columns"]) if i not in keep}
    if not constants:
        return data
    return dict(data, columns=[data["columns"][i] for i in keep], constant_columns=constants,
                rows=[[row[i] for i in keep] for row in rows])


def run_case(sample, arm, rep, key, model):
    name, tool, args, data, qa = sample
    size = estimate_tokens(DUMP(data))
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        session = MemoryStore(Path(tmp)/"memory").create_session()
        bot = agent.ExecutionAgent(key, model=model, session=session)
        # 固定首个工具调用和结果，隔离分流本身的影响。只允许模型回查临时会话内的结果。
        original_run = bot._run_tool
        original_complete = bot._completion
        stream = provider._sse_data
        prompt = agent._system_prompt("C:/demo")
        tools = agent.BASE_TOOLS
        if arm == "A":
            tools = [t for t in tools if t["function"]["name"] != "read_tool_result"]
            prompt = re.sub(r"收到带 result_id 的工具摘要时[^\n]*\n\n", "", prompt)
        first = True
        active = None
        def request(req, **kw):
            payload = json.loads(req.data)
            payload.update(stream_options={"include_usage": True}, temperature=0)
            payload.setdefault("max_tokens", 400)
            req.data = DUMP(payload).encode("utf-8")
            if req.full_url != "https://api.deepseek.com/chat/completions":
                raise RuntimeError("endpoint")
            return urlopen(req, **kw)

        def events(response):
            for part in stream(response):
                if part != b"[DONE]":
                    event = json.loads(part)
                    u = event.get("usage")
                    if u:
                        active.update(inp=u["prompt_tokens"], out=u["completion_tokens"], total=u["total_tokens"],
                                      cached=u.get("prompt_cache_hit_tokens"), model=event.get("model"))
                yield part

        def complete(messages, emit, schemas, max_tokens=None):
            nonlocal first, active
            if first:
                first = False
                return {"tool_calls": [{"id":"call_demo_01","type":"function",
                         "function":{"name":tool,"arguments":DUMP(args)}}]}
            if len(calls) >= 8:
                raise RuntimeError("request_cap")
            active = {"role":"child" if max_tokens else "main"}
            calls.append(active)
            t = perf_counter()
            def chunk(s):
                if s and "first" not in active:
                    active["first"] = round(perf_counter()-start, 3)
                emit(s)
            try:
                result = original_complete(messages, chunk, schemas, max_tokens)
                active["tools"] = [x["function"]["name"] for x in result.get("tool_calls",[])]
                if max_tokens:
                    active["digest"] = result.get("content")
                return result
            finally:
                active["seconds"] = round(perf_counter()-t, 3)

        def execute(call, cache, text, approval):
            if call["id"] == "call_demo_01" and call["function"]["name"] == tool:
                return data
            if call["function"]["name"] == "read_tool_result":
                return original_run(call, cache, text, None)
            return {"error":"仅可使用已提供的材料，不能执行其他操作。"}

        project = ResultRouter.project
        def route_result(router, name, call_id, result, remember):
            if arm == "A":
                return DUMP(result)
            if arm == "C" and call_id == "call_demo_01":
                reduced = candidate(result)
                if estimate_tokens(DUMP(reduced)) < 5000:
                    record["actual_mode"] = "constants" if reduced is not result else "direct"
                    record["view_est"] = estimate_tokens(DUMP(reduced))
                    return DUMP(reduced)
            view = project(router, name, call_id, result, remember)
            if call_id == "call_demo_01":
                record["actual_mode"] = json.loads(view).get("mode", "direct")
                record["view_est"] = estimate_tokens(view)
            return view

        with patch.object(provider, "urlopen", request), patch.object(provider, "_sse_data", events), \
             patch.object(bot, "_completion", complete), patch.object(bot, "_run_tool", execute), \
             patch.object(agent, "BASE_TOOLS", tools), patch.object(agent, "_system_prompt", return_value=prompt), \
             patch.object(ResultRouter, "project", route_result):
            for turn, (question, expected) in enumerate(qa, 1):
                calls = []
                record = dict(case=name, arm=arm, rep=rep, turn=turn, raw_est=size, question=question,
                              expected=expected, calls=calls, mode=route(tool,data,size))
                start = perf_counter()
                try:
                    answer = bot.reply(PREFIX+question)
                    record.update(answer=answer, correct=score(answer,expected))
                except Exception as e:
                    record.update(error=type(e).__name__ + (str(e) if isinstance(e,agent.ChatError) else ""))
                record["seconds"] = round(perf_counter()-start, 3)
                yield record
                if "error" in record:
                    break


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--candidate", action="store_true")
    group.add_argument("--optimized", action="store_true")
    parser.add_argument("--cases", default="small,page,log,nested,table,split")
    parser.add_argument("--rounds", type=int, choices=(1,2,3), default=2)
    parser.add_argument("--output", default="deepseek_ab.jsonl")
    opt = parser.parse_args()
    cases = [s for s in samples() if s[0] in opt.cases.split(",")]
    for name, tool, _, data, qa in cases:
        size = estimate_tokens(DUMP(data))
        print(name, size, route(tool,data,size), len(qa),flush=True)
    if not opt.live:
        return
    config = dotenv_values(ROOT/".env", interpolate=False)
    key = (os.getenv("DEEPSEEK_API_KEY") or config["DEEPSEEK_API_KEY"]).strip()
    model = (os.getenv("DEEPSEEK_MODEL") or config.get("DEEPSEEK_MODEL") or agent.DEFAULT_MODEL).strip()
    output = Path(opt.output)
    prior = [json.loads(l) for l in output.read_text(encoding="utf8").splitlines()] if output.exists() else []
    with output.open("a", encoding="utf8") as f:
        for rep in range(1,opt.rounds+1):
            for index, sample in enumerate(cases):
                arms = "D" if opt.optimized else "C" if opt.candidate else ("AB" if (rep+index)%2 else "BA")
                for arm in arms:
                    if any((r["case"],r["rep"],r["arm"]) == (sample[0],rep,arm) for r in prior):
                        continue
                    for row in run_case(sample, arm, rep, key, model):
                        f.write(DUMP(row).replace(key,"[redacted]")+"\n")
                        f.flush()
                        prior.append(row)
                        print(rep,row["case"],arm,row["turn"],row["seconds"],row.get("correct"),row.get("actual_mode"),
                              [(c["role"],c.get("inp"),c.get("out")) for c in row["calls"]],flush=True)
                        if row.get("error") == "RuntimeError" and len(row["calls"]) == 8:
                            break
                        if row.get("error") or any("total" not in c for c in row["calls"]):
                            print(ascii(row.get("error","missing usage")))
                            return
                        if sum(c.get("total",0) for r in prior for c in r["calls"]) >= 500000:
                            return


if __name__ == "__main__":
    main()
