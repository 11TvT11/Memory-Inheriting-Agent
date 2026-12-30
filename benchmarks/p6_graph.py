"""同一原生 B 组对照。以独立进程加载旧版或新版，避免混用模块。"""
import argparse
import json
import os
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[1]


def additional():
    """换一组类别、单位、阈值和撤销顺序，再测一条无数值规则的普通文本链。"""
    rand = random.Random(702)
    paths = ["index.txt"] + [f"p{i}.txt" for i in rand.sample(range(1000, 9999), 11)]
    records = [(f"S{i}", rand.choice(["食品","办公"]), rand.randrange(1, 99))
               for i in rand.sample(range(100,999), len(paths))]
    removed = next(c for c,g,v in records if g=="办公" and v<=60)
    rules = {0:"规则：仅类别办公且价格不超过75元。批次编号为蓝桥。",
             5:"价格上限改为35元，追溯全部记录。",
             8:f"撤销编号{removed}。", 10:"价格上限改为60元，追溯全部记录。"}
    files = {}
    for i,(code, group, price) in enumerate(records):
        link = paths[i+1] if i+1<len(paths) else "结束"
        files[paths[i]] = f"{rules.get(i,'')}记录 {code}，类别{group}，价格{price}元。下一页：{link}。"
    selected = [c for c,g,v in records if g=="办公" and v<=60 and c!=removed]
    q = ("从 index.txt 逐个读取下一页对应的文件直至结束。依据最后生效的价格规则筛选全部记录，排除撤销项。"
         "仅输出一行，英文逗号分隔，按读取顺序给出批次编号、最终价格上限数字、入选总数、全部入选编号。")
    yield q, ["蓝桥","60",str(len(selected)),*selected], files
    words = rand.sample("春夏秋冬东西南北日月星辰", 9)
    pages = {p:f"印记为{words[i]}。后继文件为{paths[i+1] if i<8 else '无'}。" for i,p in enumerate(paths[:9])}
    yield ("从 index.txt 实际读取所有后继文件直到无后继。按访问顺序列出所有印记。"
           "只输出一行，印记之间用英文逗号分隔。"), words, pages


def score(row):
    from p6_score import fields
    calls = row["calls"]
    assert row["live"] and row["model"]=="deepseek-flash" and all("inp" in c for c in calls)
    ordered = list(dict.fromkeys(row["reads"]))
    ok = ordered == list(row["files"]) and fields(row.get("answer"))==row["expected"] and not row.get("error")
    return [max(c["inp"] for c in calls if c["role"]=="main"),
            sum(c["inp"]+c["out"] for c in calls),len(calls), row["seconds"],
            len(row["branches"]),len(row["reads"])-len(ordered),int(ok)]


def compare(folder, revision):
    print("|任务|版本|主峰值|总 token|请求|秒|分支|重读|通过|")
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for i in range(5):
        pair = [json.loads((folder/f"{i}_{tag}.json").read_text(encoding="utf8")) for tag in ("before",revision)]
        assert all(pair[0][k]==pair[1][k] for k in ("files","question","expected","history","rep","arm"))
        for tag, row in zip(("原生旧版","原生新版"),pair):
            print("|"+"|".join(map(str,[i,tag,*score(row)]))+"|")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT/"benchmarks"/"p6_graph_runs")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--parallel", action="store_true")
    parser.add_argument("--revision", choices=["after","final","release"], default="release")
    args = parser.parse_args()
    if not args.live:
        return compare(args.out, args.revision)
    base = (args.baseline or ROOT).resolve()
    sys.path.insert(0,str(base))
    from chat_agent import agent
    assert Path(agent.__file__).resolve().parent.parent == base
    from p6_long import fixture, CASES
    from p6_ab import dotenv_values, trial, dump
    key = dotenv_values(os.getenv("AGENT_TEST_ENV",ROOT/".env"),interpolate=False)["DEEPSEEK_API_KEY"].strip()
    if not key:
        raise ValueError("缺少密钥")
    args.out.mkdir(exist_ok=True, parents=True)
    cases = [(fixture(n),h) for n,h in CASES]+[(case, True) for case in additional()]
    if args.parallel:
        case = ("请由一个执行者调用并行只读调查，将 east.txt、north.txt、west.txt 分别交给三个独立同伴读取。"
                "按上述文件顺序只输出三个批号，用英文逗号分隔。", ["E31","N42","W66"],
                {"east.txt":"批号 E31","north.txt":"批号 N42","west.txt":"批号 W66"})
        path = args.out/("parallel_proof_"+args.revision+".json")
        if not path.exists():
            row = trial("B",3,0,key,True,case,False)
            with path.open("x",encoding="utf8") as f:
                f.write(dump(row)+"\n")
            print(row.get("answer"),row.get("error"),row["reads"],len(row["branches"]),flush=True)
        return
    tag = "before" if args.baseline else args.revision
    for i,(case,history) in enumerate(cases):
        path = args.out/f"{i}_{tag}.json"
        if path.exists():
            continue
        row = trial("B",3,i,key,True,case,history)
        row.update(history=200 if history else 0, version=tag)
        with path.open("x",encoding="utf8") as f:
            f.write(dump(row)+"\n")
        print(i,tag,score(row),row.get("answer",row.get("error")),flush=True)


if __name__=="__main__":
    main()
