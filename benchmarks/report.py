"""根据逐请求用量生成不含输入原文的逐题明细与分组统计。"""
import csv
import json
from pathlib import Path
from statistics import mean, median
import sys

root = Path(__file__).resolve().parent
samples = [json.loads(s) for s in (root/"deepseek_ab.jsonl").read_text(encoding="utf8").splitlines()]
prefix = ""
if "--optimized" in sys.argv:
    prefix = "p0_"
    samples = [s for s in samples if s["arm"] == "B"]
    samples.extend(json.loads(s) for s in (root/"p0.jsonl").read_text(encoding="utf8").splitlines())
rows = []
for s in samples:
    calls = s["calls"]
    main = [c for c in calls if c["role"] == "main"]
    assert all(c["inp"] + c["out"] == c["total"] and c["model"]=="deepseek-flash" for c in calls)
    rows.append(dict(case=s["case"], turn=s["turn"], arm=s["arm"], rep=s["rep"],
                     complete=int("answer" in s), correct=s.get("correct",0),
                     first=main[0]["inp"], peak=max(c["inp"] for c in main),
                     main=sum(c["total"] for c in main),
                     child=sum(c["total"] for c in calls if c["role"]=="child"),
                     total=sum(c["total"] for c in calls),
                     cached=sum(c["cached"] for c in calls), output=sum(c["out"] for c in calls),
                     reads=sum(c["tools"].count("read_tool_result") for c in main),
                     requests=len(calls), seconds=s["seconds"], ttft=main[-1].get("first")))
with (root/(prefix+"detail.csv")).open("w",encoding="utf-8-sig",newline="") as f:
    w = csv.DictWriter(f, fieldnames=rows[0])
    w.writeheader()
    w.writerows(rows)

def describe(group, arm, items):
    subset=[r for r in items if r["arm"]==arm]
    if not subset:
        return
    total=lambda k: sum(r[k] for r in subset)
    return dict(group=group,arm=arm,n=len(subset),completed=total("complete"),correct=total("correct"),
                first=round(mean(r["first"] for r in subset),1),
                peak=round(mean(r["peak"] for r in subset),1),
                main=total("main"),child=total("child"),total=total("total"),cached=total("cached"),
                output=total("output"),reads=total("reads"),requests=total("requests"),
                mean_s=round(mean(r["seconds"] for r in subset),3),
                median_s=round(median(r["seconds"] for r in subset),3),
                first_text_s=round(mean(r["ttft"] for r in subset if r["ttft"]),3) if total("complete") else None)

paired = [r for r in rows if r["case"] != "longpage"]
groups = {"all":paired, "normal":[r for r in paired if r["case"]!="split"],
          "medium":[r for r in paired if r["case"] not in ("split","small")],
          "stress_included":[r for r in paired if r["case"]!="small"]}
groups.update({k:[r for r in rows if r["case"]==k] for k in dict.fromkeys(r["case"] for r in rows)})
groups.update({"table_"+str(i):[r for r in rows if r["case"]=="table" and r["turn"]==i] for i in (1,2,3)})
with (root/(prefix+"summary.csv")).open("w",encoding="utf-8-sig",newline="") as f:
    w=csv.DictWriter(f,fieldnames=describe("all","B",rows))
    w.writeheader()
    for group,items in groups.items():
        for arm in "ABCD":
            if arm=="C" and group in ("all","normal"):
                continue
            record=describe(group,arm,items)
            if record:
                w.writerow(record)
print(len(rows),sum(r["requests"] for r in rows),sum(r["total"] for r in rows))
