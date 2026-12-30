"""离线复核 P6 配对样本。严格评分要求实际读完指定文件并精确匹配所有字段。"""
from collections import Counter
from pathlib import Path
from statistics import median
import argparse
import json
import re

ROOT = Path(__file__).resolve().parent
ARMS = "ABCDEF"


def fields(text):
    """沿用上次口径，忽略空白和中英文逗号差异。"""
    return re.split("[,，]", re.sub(r"\s", "", text or ""))


def cross_check(row):
    """用实际文件内容重算各项差值，不使用模型自述或预设的赢家。"""
    old, new = [
        {k:int(v) for k,v in re.findall(r"([甲乙丙])(\d+)", row["files"][f+".txt"])}
        for f in ("old","new")
    ]
    assert old.keys() == new.keys() == set("甲乙丙")
    values = {k:[k,str(v),str(new[k]),str(new[k]-v)] for k,v in old.items()}
    best = max(values, key=lambda k:int(values[k][-1]))
    assert row["expected"] == values[best]
    return values


def evaluate(row):
    calls = row["calls"]
    reports = row["reports"]
    expected = row["expected"]
    paths = set(row["files"])
    output = fields(row.get("answer"))
    passed = output == expected and set(row["reads"]) == paths and "error" not in row
    # 区分首次完整执行与并行分工。只将同一请求中再次覆盖全部文件的派遣计作完整重派。
    full = []
    seen = set()
    reread = 0
    for report in reports:
        b = row["branches"][report["task_id"]]
        taken = set(b["reads"]) & paths
        if taken and taken <= seen:
            reread += 1
        seen.update(taken)
        if taken == paths:
            full.append(b)
    first = full[0] if full else {}
    first_ok = fields(first.get("product")) == expected
    repeat = len(full) > 1
    values = cross_check(row) if row["kind"] == 2 else {}
    wrong = ""
    if not passed:
        if "error" in row:
            wrong = row["error"]
        elif set(row["reads"]) != paths:
            wrong = "未读全"
        elif values and output == values.get(output[0]):
            wrong = "选错最大项"
        else:
            wrong = "字段或格式不符"
    repeat_ids = {b["task_id"] for b in reports[1:]} if repeat else set()
    main = [c for c in calls if c["role"]=="main"]
    extra = sum(c["node"] in repeat_ids for c in calls) + max(0,len(main)-2) if repeat else 0
    return dict(
        peak=max([c.get("inp",0) for c in main] or [0]),
        inp=sum(c.get("inp",0) for c in calls),
        hit=sum(c.get("hit") or 0 for c in calls),
        total=sum(c.get("inp",0)+c.get("out",0) for c in calls),
        calls=len(calls), seconds=row["seconds"], ok=int(passed), error=wrong,
        main=len(main), plan=sum(c["role"]=="plan" for c in calls),
        worker=sum(c["role"]=="worker" for c in calls),
        complete=len(full), first=int(first_ok), repeat=int(repeat), extra=extra,
        reread=reread, missing=sum("inp" not in c for c in calls),
        rejected=int(bool(first.get("issue"))), rejected_ok=int(first_ok and bool(first.get("issue"))),
        fixed=int(repeat and not first_ok and passed), lost=int(repeat and first_ok and not passed),
        first_already=int(repeat and first_ok), rejected_repeat=int(repeat and bool(first.get("issue"))),
        last_ok=bool(full and fields(full[-1]["product"])==expected),
        pos=list(values).index(expected[0])+1 if values else None,
        chose=list(values).index(output[0])+1 if output[0] in values else None,
        rule_gap=bool(repeat and re.search('证据|核验|partial',full[1]["contract"].get("rationale",""))),
        **{key:row[key] for key in ("kind","arm","rep")})


def load(path, partial=False):
    rows={}
    cases={}
    for file in sorted(path.glob("??_?.json")):
        row=json.loads(file.read_text(encoding="utf8"))
        assert row["live"] and row["model"]=="deepseek-flash"
        i=int(file.stem[:2])
        assert row["arm"]==file.stem[-1]
        data=[row[k] for k in ("kind","rep","expected","files","question")]
        assert data==cases.setdefault(i,data)
        rows[i,row["arm"]]=evaluate(row)
    if not partial:
        assert set(rows)=={(i,a) for i in range(15) for a in ARMS}
        assert len({(v[0],v[1]) for v in cases.values()})==15
    return rows


def tables(rows):
    for title,end in (("原题",9),("全部",15)):
        print("\n### "+title+"\n")
        print("|组|题数|主输入峰值中位数|累计 token|请求|耗时中位数（秒）|正确|跨文件正确|完整重派题数|")
        print("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for arm in ARMS:
            rs=[r for (i,a),r in rows.items() if a==arm and i<end]
            if not rs:
                continue
            def total(k):
                return sum(r[k] for r in rs)
            cross=[r for r in rs if r["kind"]==2]
            print(f'|{arm}|{len(rs)}|{median(r["peak"] for r in rs):,}|{total("total"):,}|'
                  f'{total("calls")}|{median(r["seconds"] for r in rs):.3f}|{total("ok")}|'
                  f'{sum(r["ok"] for r in cross)}/{len(cross)}|{total("repeat")}|')
    print("\n### 请求与验收\n")
    keys="main plan worker missing complete first rejected rejected_ok repeat rejected_repeat first_already fixed lost extra reread rule_gap inp hit".split()
    print("组 "+" ".join(keys))
    for arm in ARMS:
        rs=[r for (_,a),r in rows.items() if a==arm]
        print(arm,*[sum(r[k] for r in rs) for k in keys])
    print("\n### 跨文件逐题结果\n")
    for (i,a),r in rows.items():
        if a=="A" and r["kind"]==2:
            print(i,"赢家位置",r["pos"],"各组选择位置",*[rows.get((i,x),{}).get("chose") for x in ARMS])
    print("错误分类", Counter(r["error"] for r in rows.values() if not r["ok"]))


def paired(path, source):
    """核验固定合同与真实派遣一致，分别统计首轮输入和后续输入。"""
    rows = load(path, partial=True)
    indices = [2, 5, 8, *range(9, 15)]
    assert set(rows) == {(i, a) for i in indices for a in "EF"}
    print("\n### 固定合同复核\n")
    print("题号 首次输入相同 全部输入相同 E正确 F正确")
    for i in indices:
        def read(folder, arm):
            return json.loads((folder / f"{i:02}_{arm}.json").read_text(encoding="utf8"))

        base = read(source, "F")
        contract = next(iter(base["branches"].values()))["contract"]
        hashes = []
        for arm in "EF":
            row = read(path, arm)
            assert row["fixed"] and len(row["branches"]) == 1
            assert next(iter(row["branches"].values()))["contract"] == contract
            assert all(row[k] == base[k] for k in ("files", "expected", "question", "rep", "kind"))
            assert all(c["role"] == "worker" for c in row["calls"])
            assert len(row["input_hashes"]) == len(row["calls"])
            hashes.append(row["input_hashes"])
        print(i, hashes[0][0] == hashes[1][0], hashes[0] == hashes[1],
              rows[i, "E"]["ok"], rows[i, "F"]["ok"])
    for arm in "EF":
        data = [rows[i, arm] for i in indices]
        print(arm, "正确、请求、总 token、缺失用量",
              *[sum(r[k] for r in data) for k in ("ok", "calls", "total", "missing")])


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--path",type=Path,default=ROOT/"p6_runs")
    parser.add_argument("--partial",action="store_true")
    parser.add_argument("--fixed",type=Path)
    args=parser.parse_args()
    tables(load(args.path,args.partial))
    if args.fixed:
        paired(args.fixed, args.path)
