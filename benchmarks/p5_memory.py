"""离线验证接近一百万本地预算时的并行继承与隔离。摘要器替身只核对分片，不评价模型质量。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import json

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from chat_agent.branches import BranchContext
from chat_agent.context_manager import WorkingContext
from chat_agent.memory import Snapshot


def run():
    history = [(i,[dict(role="user",content="对照资料"*1200+f"编号{i}"),
                   dict(role="assistant",content="已核查")]) for i in range(1,201)]
    original = Snapshot("不要写入","放弃乙因月费",0,history)
    before = repr(original)

    def simulate(goal):
        fragments = []
        def summarize(messages,emit,tools,max_tokens=None):
            data=json.loads(messages[-1]["content"])
            assert goal in data["material_type"]
            assert manager._input_size(messages,tools)<=manager.budget
            fragments.append(data["fragment"])
            return {"content":goal+"：仅保留分支的本地摘要"}
        manager=BranchContext(None,"",summarize,1000000,10000)
        manager.objective=goal
        snapshot=manager.inherit(original,original.goal)
        question=[dict(role="user",content=goal)]
        initial=manager._input_size(manager._memory_messages(snapshot,question,"执行"),[])
        view,messages=manager.prepare_context(snapshot,question,[],"执行",WorkingContext())
        material=json.loads("".join(fragments))
        assert material["earlier"]==original.summary
        assert [i for i,_ in material["turns"]]+[i for i,_ in view.turns]==list(range(1,201))
        assert manager.used<=manager.budget and initial>=950000
        assert goal in view.summary and original.goal in messages[1]["content"]
        return dict(goal=goal,initial=initial,after=manager.used,through=view.compacted_through,fragments=len(fragments))

    with ThreadPoolExecutor(max_workers=3) as pool:
        result=list(pool.map(simulate,["调查成本","核实替代方案","复核约束"]))
    assert repr(original)==before
    print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    run()
