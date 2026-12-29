"""按源码指纹配对复核两版 P5 的固定派遣实验，独立列出调整记录诊断。"""
import json
from statistics import median

from p5_score import ROOT, score


def read(mode, case, rep, audit=False):
    stem = f"p5_{mode}_{case}_{rep}_fixed_local" + ("_audit" if audit else "")
    item = json.loads((ROOT/(stem+".json")).read_text(encoding="utf8"))
    assert item["name"] == stem and item["model"] == "deepseek-flash"
    value = score(item)
    plans = [e["state"] for e in item["events"] if e["kind"] == "plan"]
    value.update(
        hash=item["sha256"], quality=value["grounded"] and value["both"],
        accepted=item.get("reports") == ["completed","completed"],
        revisions=sum(len(p["revisions"]) for p in plans),
        checks=sum(len(p["checks"]) for p in plans),
        linked=sum(bool(c["evidence"]) and all(i in p["sources"].values() or i.startswith("H")
                   for i in c["evidence"]) for p in plans for c in p["checks"]),
        planning=sum(bool(c.get("planning")) for c in item["calls"]),
        reads=sum(e["kind"] == "read" for e in item["events"]),
        untouched=item.get("parent_through") == 0,
        compressed=item.get("compressed") == ([0,0] if mode == "full" else [1,1]))
    return value


def show(name, rows):
    def total(key):
        return sum(row[key] for row in rows)

    def middle(key):
        return median(row[key] for row in rows)

    rate = 100*total("cached")/max(total("inputs"),1)
    print(f'| {name} | {len(rows)} | {middle("peak"):,} | {middle("total"):,} | {rate:.2f}% | '
          f'{middle("seconds"):.3f} | {total("searches")} | {total("direct")} | {total("quality")} | '
          f'{total("accepted")} | {total("linked")}/{total("checks")} |')
    for row in rows:
        if not all(row[k] for k in ("success","untouched","compressed","accepted","direct","quality")) or row["missing"]:
            print("需复核",row["name"],row["status"])


def main():
    print("| 分组 | 题数 | 主峰值 | 总量 | 命中率 | 秒 | 历史搜索 | 独立判断 | 最终通过 | 双分支完成 | 证据绑定 |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for version in ("基线","重构"):
        rows = []
        for mode in ("full","compact","large"):
            cases = ["region"] if mode == "large" else ["region","price","steady","decoy"]
            rep = 10 if version == "基线" else 16
            group = [read(mode,c,rep) for c in cases]
            show(version+" "+mode, group)
            rows.extend(group)
        show(version+"合计",rows)
        assert len({r["hash"] for r in rows}) == 1
        print(version, rows[0]["hash"], "调用",sum(r["count"] for r in rows),
              "全链路总量",sum(r["total"] for r in rows),"规划",sum(r["planning"] for r in rows),
              "读取",sum(r["reads"] for r in rows))
    for case in ("region","steady"):
        audit = read("compact",case,15,True)
        assert audit["hash"] == rows[0]["hash"]
        show("调整诊断 "+case,[audit])
        print("调整记录",audit["revisions"])


if __name__ == "__main__":
    main()
