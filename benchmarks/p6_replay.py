"""固定派遣复核。E/F 共享 F 首次派遣，只有执行层使用真实模型。"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
from unittest.mock import patch

from p6_ab import ROOT, TASKS, dump, provider, trial, dotenv_values

SOURCE = ROOT/"benchmarks"/"p6_runs"
complete = provider.complete


def replay(i, arm, key, source_dir):
    source=json.loads((source_dir/f"{i:02}_F.json").read_text(encoding="utf8"))
    contract=next(iter(source["branches"].values()))["contract"]
    inputs=[]
    def measured(model,secret,messages,emit,tools,*args):
        if any(t["function"]["name"]=="dispatch_task" for t in tools):
            usage=dict(prompt_tokens=0,completion_tokens=0)
            if messages[-1]["role"]=="user":
                fn=dict(name="dispatch_task",arguments=dump(contract))
                return dict(tool_calls=[dict(id='fixed',type='function',function=fn)],usage=usage)
            return dict(content="仅记录首轮执行结果",usage=usage)
        # 忽略每次动态分配的调用编号，保留角色、文本、工具定义和参数。
        normalized=json.loads(dump(messages))
        for m in normalized:
            m.pop("tool_call_id",None)
            for call in m.get("tool_calls",[]):
                call.pop("id",None)
            if m.get('content') is None:
                m["content"]=""
        data=json.dumps([normalized,tools],sort_keys=True,ensure_ascii=False)
        inputs.append(sha256(data.encode()).hexdigest())
        return complete(model,secret,messages,emit,tools,*args)
    with patch.object(provider,"complete",measured):
        result=trial(arm,*TASKS[i],key,True)
    result["calls"]=[c for c in result["calls"] if c["role"]!="main"]
    result.pop("answer",None)
    result["input_hashes"]=inputs
    result["fixed"]=True
    if not result.get("error"):
        assert len(result["branches"])==1
        result["answer"]=next(iter(result["branches"].values()))["product"]
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--out",type=Path)
    parser.add_argument("--source",type=Path,default=SOURCE)
    args=parser.parse_args()
    if not args.live or not args.out:
        parser.exit(message="只做预览。正式复核需 --live --out 新目录，9 对跨文件任务。\n")
    key=dotenv_values(os.getenv("AGENT_TEST_ENV",ROOT/".env"),interpolate=False)["DEEPSEEK_API_KEY"].strip()
    if not key:
        raise ValueError("未配置密钥")
    args.out.mkdir(exist_ok=True,parents=True)
    for i,(kind,r) in enumerate(TASKS):
        if kind!=2:
            continue
        for arm in ("EF" if r%2==0 else "FE"):
            path=args.out/f"{i:02}_{arm}.json"
            if path.exists():
                continue
            result=replay(i,arm,key,args.source)
            with path.open("x",encoding="utf8") as f:
                f.write(dump(result)+"\n")
            print(i,arm,result.get("answer",result.get("error")),flush=True)
