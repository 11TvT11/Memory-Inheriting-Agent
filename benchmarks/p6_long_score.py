"""按文件内容独立重建审计链和参考答案，不调用模型。"""
import argparse
import json
import re
from pathlib import Path
from p6_score import fields


def verify(row):
    files = row["files"]
    chain = []
    records = {}
    revoked = set()
    path = "start.txt"
    while path != "结束":
        assert path in files and path not in chain
        chain.append(path)
        text = files[path]
        if len(chain) == 1:
            city, limit, project = re.search(r"仅正式区(\w+)且延迟不超过(\d+)毫秒。项目代号为(\w+)", text).groups()
        change = re.search(r"上限改为(\d+)毫秒", text)
        if change:
            limit = change[1]
        revoked.update(re.findall(r"撤销编号(R\d+)", text))
        code, region, latency = re.search(r"正式记录 (R\d+)，正式区(\w+)，延迟(\d+)毫秒", text).groups()
        assert code not in records
        records[code] = (region, int(latency))
        path = re.search("下一页：([^。]+)", text)[1]
    assert len(chain) == len(files)
    selected = [k for k,(r,t) in records.items() if k not in revoked and r == city and t <= int(limit)]
    assert row["expected"] == [project, limit, str(len(selected)), *selected]
    return chain, selected


def score(row):
    chain, selected = verify(row)
    # 允许中途重读，首次出现的页须依次覆盖整条链。
    reads = list(dict.fromkeys(row["reads"]))
    answer = fields(row.get("answer"))
    ids = re.findall(r"R\d+", row.get("answer",""))
    ok = reads == chain and answer == row["expected"] and not row.get("error")
    calls = row["calls"]
    assert all("inp" in c and "out" in c for c in calls)
    main = [c for c in calls if c["role"]=="main"]
    peak = max(c["inp"] for c in main)
    branch = max([c["inp"] for c in calls if c["role"]=="worker"] or [0])
    total = sum(c["inp"]+c["out"] for c in calls)
    status = row.get("error") or ("通过" if ok else "未读全" if reads != chain else "答案不符")
    return [row["arm"], peak, branch, total, len(calls), row["seconds"], len(reads),
            len(row["reads"])-len(reads), len(row["branches"]), len(set(ids)&set(selected)),
            len(set(ids)-set(selected)), "有" if any(c["trace_in_input"] for c in main) else "无", status]


def tables(folder, partial):
    for i,(size,history) in enumerate([(5,0),(15,0),(15,200)]):
        print(f"\n### {size} 步，已有 {history} 轮历史\n")
        print("|组|主峰值|分支峰值|总 token|请求|秒|已读页|重读|分支数|命中编号|多选|主输入含日志标记|交付|")
        print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|")
        case = None
        for arm in "ABCDEF":
            path = folder / f"{i}_{arm}.json"
            if partial and not path.exists():
                continue
            row = json.loads(path.read_text(encoding="utf8"))
            assert row["arm"] == arm and row["live"] and row["model"]=="deepseek-flash"
            assert len(row["files"])==size and row["history"]==history
            data = [row[k] for k in ("files","question","expected")]
            if case is None:
                case = data
            assert data == case
            print("|"+"|".join(map(str,score(row)))+"|")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", type=Path, default=Path(__file__).parent/"p6_long_runs")
    parser.add_argument("--partial", action="store_true")
    args = parser.parse_args()
    tables(args.path, args.partial)
