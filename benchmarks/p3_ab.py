"""在独立进程中运行一个版本，保证两组使用相同的合成输入和计时逻辑。"""
import argparse
import io
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("version", choices=("p2","p3"))
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--cases", nargs="+", choices=("history","file","mixed"), default=["history","file","mixed"])
    parser.add_argument("--rep",type=int,default=1)
    parser.add_argument("--warm",action="store_true",help="在同一会话连续四次读取已变化的合成文件")
    args = parser.parse_args()
    if args.warm:
        args.cases = ["file"]
    with TemporaryDirectory(dir=ROOT) as temp:
        if args.version=="p2":
            archive = subprocess.check_output(["git","archive","--format=zip",
                "e55383ccd16499bf93784b24ace8506969c6e50c","chat_agent"])
            with zipfile.ZipFile(io.BytesIO(archive)) as source:
                source.extractall(temp)
            sys.path.insert(0,temp)
            import chat_agent
            assert Path(chat_agent.__file__).resolve().parent.parent == Path(temp).resolve()
        from decision_ab import run
        for case in args.cases:
            label = "warm" if args.warm else case
            path = ROOT/"benchmarks"/f"p3_{args.version}_{label}_{args.rep}.json"
            if args.live and path.exists():
                raise FileExistsError(path)
            run(case,"new",args.live,path,args.rep,4 if args.warm else 1)


if __name__=="__main__":
    main()
