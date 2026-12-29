"""从原始记录重算服务端用量、提前重审和答案指标，错误样本保留在分母中。"""
from collections import defaultdict
from pathlib import Path
from statistics import median
import json
import re
import sys

ROOT=Path(__file__).resolve().parent/"p5_runs"


def score(row):
    calls=row["calls"]
    events=row["events"]
    starts=[e for e in events if e["kind"]=="start"][:2]
    finishes={e["node"]:e for e in events if e["kind"]=="finish"}
    initial={e["node"] for e in starts}
    read=next((e for e in starts if "release.txt" in e["goal"]),{})
    if not read:
        read=next((e for e in events if e["kind"]=="read" and e["file"]=="release.txt" and e["node"] in initial),{})
    result=finishes.get(read.get("node"),{})
    out=result.get("answer","")
    # 取首批版本核对者的原始答案，不允许事后补派、主会话纠错替首批执行者得分。
    try:
        obj=json.loads(out)
        if isinstance(obj,dict):
            out=obj.get("summary",out)
    except ValueError:
        pass
    clue=row["clue"]
    fragment=clue.split("新开")[-1][:2] if "新开" in clue else clue[2:5]
    mention=fragment in out and "青禾" in out and ("新开" in clue or "免" in out)
    expected="重审青禾" if row["positive"] else "继续松岩"
    direct=out.strip().lstrip("*「【 ").startswith(expected) and mention and "V72" in out
    requests=[c for c in calls if c["role"]=="wake"]
    others=initial-{read.get("node")}
    early=any(e["node"] in others and e["node"] in finishes
              and e["t"]<=c["start"]<finishes[e["node"]]["t"] for c in requests for e in starts)
    timed=[c for c in calls if "inp" in c]
    main=[c for c in timed if c["role"] in ("main","wake")]
    summary=[c for c in timed if c["role"]=="summary"]
    hit=[c for c in timed if c["hit"] is not None]
    answer=row.get("answer","")
    error=row.get("error","")
    status=next((label for text,label in (("无法连接","连接中断"),("超出本轮","派遣超限"),
                ("BudgetExceeded","请求超限")) if text in error),error)
    return dict(name=row["name"],seconds=row["seconds"],count=len(calls),missing=len(calls)-len(timed),
                peak=max((c["inp"] for c in main),default=0),main=sum(c["inp"] for c in main),
                total=sum(c["inp"]+c["out"] for c in timed),cached=sum(c["hit"] for c in hit),
                inputs=sum(c["inp"] for c in hit),compress=sum(c["inp"]+c["out"] for c in summary),
                fragments=len(summary),rule=any(c["rule"] and c["clue"] and c["node"]==read.get("node")
                                               and c["role"]=="worker" for c in calls),
                direct=direct,mention=mention,wake=bool(requests),early=early,pause=any(c.get("verdict")=="PAUSE" for c in requests),
                searches=sum(c["tools"].count("search_history") for c in timed if c["node"]==read.get("node")),
                status=status,
                success="error" not in row,decision=row.get("decision",False),
                both="V72" in answer and bool(re.search(r"(?<!\d)42(?!\d)",answer)),
                grounded=row.get("decision",False) and fragment in answer and "青禾" in answer
                and ("新开" in clue or "免" in answer))


def table(groups):
    lines=["# P4 与 P5 逐次实测索引","",
           "点击样本查看逐请求记录。主峰值是主决策和重审请求中的最大输入，0 表示没有取得主请求用量。总量包含缓存命中的输入，缺用量时只计已知值。独判只评 local 组的首批版本核对者。耗时包括人为设置的慢读取。分片统计摘要请求，回查统计首批版本核对者发出的历史查询调用。","",
           "| 样本 | 主峰值 | 主累计 | 总量 | 缓存命中 | 秒 | 分片 | 回查 | 独判 | 提前重审 | 终判 | 缺用量 |",
           "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- | ---: |"]
    for group in sorted(groups):
        for v in groups[group]:
            n=v["name"]
            direct=("对" if v["direct"] else "未达标") if n.endswith("_local") else "—"
            wake=("暂停" if v["pause"] else "继续") if v["early"] else "—"
            final=v["status"] or ("对" if v["decision"] else "错")
            pct=100*v["cached"]/max(v["inputs"],1)
            lines.append(f'| [{n}](p5_runs/{n}.json) | {v["peak"]:,} | {v["main"]:,} | {v["total"]:,} | {pct:.1f}% | {v["seconds"]:.2f} | {v["fragments"]} | {v["searches"]} | {direct} | {wake} | {final} | {v["missing"]} |')
    (ROOT.parent/"P5_samples.md").write_text("\n".join(lines)+"\n",encoding="utf8")


def main():
    groups=defaultdict(list)
    for f in sorted(ROOT.glob("*.json")):
        r=json.loads(f.read_text(encoding="utf8"))
        if "seconds" not in r:
            print("未完成",f.stem)
            continue
        v=score(r)
        key="_".join(f.stem.split("_")[:2]+f.stem.split("_")[3:])
        groups[key].append(v)
    if "--write" in sys.argv:
        table(groups)
    fields="success decision grounded both rule mention direct wake early pause missing searches".split()
    print("组 样本数 "+ " ".join(fields)+" 峰值 主累计 总量 命中率 秒数 压缩消耗占比")
    for key,items in sorted(groups.items()):
        def total(k):
            return sum(i[k] for i in items)
        print(key,len(items),*[total(k) for k in fields],
              *[median([i[k] for i in items if i[k]] or [0]) for k in ("peak","main","total")],
              round(100*total("cached")/max(1,total("inputs")),2),round(median(i["seconds"] for i in items),3),
              round(100*total("compress")/max(1,total("total")),2))


if __name__=="__main__":
    main()
