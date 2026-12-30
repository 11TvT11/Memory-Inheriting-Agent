"""P6 长任务。每个档位只发一次用户请求，逐步发现下一份文件。"""
import argparse
import os
import random
from pathlib import Path

from p6_ab import ROOT, dotenv_values, dump, trial


def fixture(count):
    rng = random.Random(601)
    paths = ["start.txt"] + [f"d{x}.txt" for x in rng.sample(range(10000, 99999), count-1)]
    files = {}
    values = {}
    for i, path in enumerate(paths):
        next_path = paths[i+1] if i+1 < count else "结束"
        # 早期规则和最后一次更新会改变不同记录的入选资格。
        city = "重庆" if i % 4 == 1 else "成都"
        delay = [41, 33, 37, 49, 43, 28, 46][i % 7]
        code = f"R{rng.randint(1000, 9999)}"
        values[code] = (city, delay)
        note = ""
        if i == 0:
            note = "初始规则：仅正式区成都且延迟不超过50毫秒。项目代号为云杉。"
        if i == count-2:
            note = "规则修订：延迟上限改为43毫秒，追溯全部记录，其他条件不变。"
        if i == count-1:
            revoked = list(values)[2]
            note = f"审计更正：撤销编号{revoked}，不得入选。"
        filler = " ".join(f"测试节点{j}延迟{rng.randrange(10, 80)}毫秒" for j in range(24))
        files[path] = (f"审计页{i+1}。{note} 正式记录 {code}，正式区{city}，延迟{delay}毫秒。"
                       f"下一页：{next_path}。以下均为无关测试日志。TRACEONLY{i:03} {filler}")
    assert len(values) == count
    selected = [c for c,(city,ms) in values.items() if city=="成都" and ms<=43 and c!=revoked]
    question = ("完成一次全链路审计。从 start.txt 开始，逐页实际读取下一页指向的文件，直到结束。"
                "每页有一条正式记录，忽略测试日志。按最终生效规则追溯全部正式记录，排除被撤销项。"
                "只返回一行英文逗号分隔的项目代号、最终延迟上限数字、入选总数、全部入选编号（按读取顺序逐个用逗号分隔）。")
    return question, ["云杉", "43", str(len(selected)), *selected], files


CASES = [(5, False), (15, False), (15, True)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if not args.live:
        for n, history in CASES:
            print(n, history, fixture(n)[1])
        return
    if not args.out:
        parser.error("在线运行需指定结果目录")
    key = dotenv_values(os.getenv("AGENT_TEST_ENV",ROOT/".env"),interpolate=False)["DEEPSEEK_API_KEY"].strip()
    if not key:
        raise ValueError("缺少密钥")
    args.out.mkdir(parents=True, exist_ok=True)
    for i,(n,history) in enumerate(CASES):
        for arm in ("ABCDEF","FEDCBA","CDEFAB")[i]:
            path = args.out / f"{i}_{arm}.json"
            if path.exists():
                continue
            row = trial(arm, 3, i, key, True, fixture(n), history)
            row["history"] = 200 if history else 0
            with path.open("x", encoding="utf8") as f:
                f.write(dump(row)+"\n")
            print(i, arm, len(row["calls"]), len(row["reads"]), row["seconds"],
                  row.get("error", row.get("answer","")[:95]), flush=True)
            if not any("inp" in c for c in row["calls"]):
                raise RuntimeError("无用量返回，停止排查")


if __name__ == "__main__":
    main()
