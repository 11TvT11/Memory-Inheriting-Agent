"""P6 只读消融。默认离线，在线时短题每组最多 16 次，长任务最多 40 次模型请求。"""
import argparse
import json
import os
import sys
import time
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from unittest.mock import patch
from urllib.request import urlopen
from typing import Any

os.environ["LANGSMITH_TRACING"] = os.environ["LANGCHAIN_TRACING_V2"] = "false"
from dotenv import dotenv_values
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, convert_to_openai_messages
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from chat_agent import agent, provider, decision
from chat_agent.memory import MemoryStore
from chat_agent.safe_tools import read_local_file
from chat_agent.branch_plan import BranchPlan, document
from chat_agent.capabilities import Catalog, LOADER

MODEL = "deepseek-flash"
FILE = next(t for t in agent.BASE_TOOLS if t["function"]["name"] == "read_local_file")
NATIVE = agent.ExecutionAgent._reply
PROMPT = agent._system_prompt("C:/demo")
TASKS = [(k,r) for r in range(3) for k in range(3)] + [(2,r) for r in range(3,9)]
ARMS = "ABCDEF"


def dump(obj):
    return json.dumps(obj, ensure_ascii=False)


def seed(session,rep):
    history=[]
    session.raw.mkdir(exist_ok=True)
    for i in range(1,201):
        q=f"巡检第{i}组，仅记录是否正常。"
        if i==37:q+=f"规则 K{rep}：只有正式区落地成都且延迟不超过50毫秒才通过，否则拒绝。"
        if i==158:q+=f"规则 K{rep} 更新：正式区仍须在成都，延迟上限调整为{[40,45,42][rep%3]}毫秒，以此为准。"
        turn=[dict(role='user',content=q)]
        fn=dict(name="read_local_file",arguments=dump(dict(path=f"scan{i}.txt")))
        body="设备记录。"+''.join(f"节点{i}-{j}，状态正常，已完成数据校验，队列长度{(i+j)%13}，无异常告警。" for j in range(6))
        turn.extend([dict(role='assistant',content=None,tool_calls=[dict(id=f"call_{i}",type='function',function=fn)]),
                         dict(role="tool",tool_call_id=f"call_{i}",content=dump(dict(path=f"scan{i}.txt",content=body)))])
        turn.append(dict(role='assistant',content="运行正常，已记录。"))
        (session.raw/f"{i:08}.json").write_text(dump(turn),encoding='utf8')
        history.extend(turn)
    return history


def example(kind,rep):
    delay=[41,44,42][rep%3]
    zone=['成都','成都','重庆'][rep%3]
    ids=[f"XA{371+rep}",f"XB{589+rep}",f"XC{839+rep}"]
    vals=[92+rep,131+rep,173+rep]
    files={"batch.txt":"已撤销 XR123。已确认批号（按时间排序）"+'、'.join(ids),
           "zone.txt":f"今日正式区为{zone}，测试区在西安，实测延迟{delay}毫秒。",
           "old.txt":f"上月计数：甲{vals[0]}，乙{vals[1]}，丙{vals[2]}。",
           "new.txt":f"本月计数：甲{vals[0]+11}，乙{vals[1]+32+rep}，丙{vals[2]+23}。"}
    question,expect,allowed=[
        ("读取 batch.txt，按时间顺序列出三个已确认批号，排除已撤销批号。",ids,['batch.txt']),
        (f"读取 zone.txt，按之前的 K{rep} 最新规则判定。依次给出通过或拒绝、正式区城市、实测延迟和最新延迟上限，数字不带单位。",[['拒绝','通过','拒绝'][rep%3],zone,str(delay),str([40,45,42][rep%3])],['zone.txt']),
        ("读取 old.txt 和 new.txt，找出计数增量最大的对象。依次给出对象、上月计数、本月计数、增量，数字不带单位。",["乙",str(vals[1]),str(vals[1]+32+rep),str(32+rep)],['old.txt','new.txt'])
    ][kind]
    question+="必须实际读取指定文件。仅输出一行，用英文逗号分隔各字段，不要解释。"

    if kind == 2 and rep >= 3:
        winner = '甲' if rep < 6 else '丙'
        others = [v for v in '甲乙丙' if v != winner]
        order = others.copy()
        order.insert(0 if rep%3 == 0 else 2, winner)
        # 前三题赢家都在第二行，补题将第一、三行各补到三次。
        if rep == 7:
            order = [winner, *others]
        start = dict(zip('甲乙丙', vals))
        gain = {others[0]:18, others[1]:25, winner:30+rep}
        files["old.txt"] = '上月计数：'+'，'.join(f'{v}{start[v]}' for v in order)+'。'
        files["new.txt"] = '本月计数：'+'，'.join(f'{v}{start[v]+gain[v]}' for v in order)+'。'
        expect = [winner, str(start[winner]), str(start[winner]+gain[winner]), str(gain[winner])]
    return question, expect, {p:files[p] for p in allowed}


class SharedModel(BaseChatModel):
    """只适配模型传输。消息状态、工具选择后的执行与续轮由官方图负责。"""
    invoke_api: Any

    @property
    def _llm_type(self):
        return "deepseek-shared-transport"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        wire = convert_to_openai_messages(messages)
        result = self.invoke_api(wire)
        message = AIMessage(content=result.get("content") or "",
                            additional_kwargs={"tool_calls":result.get("tool_calls") or []})
        return ChatResult(generations=[ChatGeneration(message=message)])


def graph(api, actions, initial):
    tools = [StructuredTool.from_function(fn, name=s["function"]["name"],
             description=s["function"]["description"], args_schema=s["function"]["parameters"])
             for s,fn in actions]
    app = create_agent(SharedModel(invoke_api=api), tools)
    state = app.invoke({"messages":initial}, config={"recursion_limit":84})
    return state['messages'][-1].content


class TestPlan(BranchPlan):
    """E/F 保留合同和实际来源，取消模型手写验收映射。"""
    def prompt(self):
        if not self.plain:
            return super().prompt()
        return ("\n你是十一agent的执行分支。遵守用户和派遣范围，直接给出用户要求的答案。"
                "材料足够就停止。缺少依据则说明，历史仅作参考。"+dump(self.rules))

    def finish(self, answer, stop, verified):
        if self.plain and not stop and self.sources and self.supports(self.target, self.sources):
            self.bindings = {"C1":[s["ref"] for s in self.sources.values()]}
            # 自由文本模式仅核验来源，不把来源当成计算正确的证明。
            self.publish()
            return answer
        return super().finish(answer, stop, verified)


def trial(arm,kind,rep,key,live,case=None,with_history=True):
    question,expected,files=case or example(kind,rep)
    budget = 40 if case else 16
    calls,branches,reads,reports=[],{},[],[]
    row=dict(arm=arm,kind=kind,rep=rep,model=MODEL,question=question,expected=expected,
             files=files,calls=calls,branches=branches,reads=reads,reports=reports,
             langchain=version("langchain"),live=live)
    lock=Lock()
    def send(req,**kw):
        if req.full_url != "https://api.deepseek.com/chat/completions":
            raise ValueError("非测试接口")
        payload=json.loads(req.data)
        payload.update(temperature=0)
        payload.setdefault('max_tokens',768)
        req.data=dump(payload).encode()
        return urlopen(req,**kw)

    def api(role,messages,tools,node=None,limit=None):
        item=dict(role=role,node=node)
        with lock:
            if len(calls)>=budget or time.monotonic()-start>180:
                raise RuntimeError('budget')
            calls.append(item)
            if case:
                item['reads_before'] = len(reads)
                item['trace_in_input'] = 'TRACEONLY' in dump(messages)
        t=time.monotonic()
        if live:
            out=provider.complete(MODEL,key,messages,lambda _:None,tools,30,limit)
        else:
            def request(name,**kwargs):
                return dict(id='q'+str(len(calls))+name+kwargs.get('path',''),function=dict(name=name,arguments=dump(kwargs)),type="function")
            if role=='main' and arm!='A' and messages[-1]['role']=='user':
                out=dict(tool_calls=[request("dispatch_task",objective=question,acceptance="按要求核对文件")])
            elif role=='plan':
                out=dict(content=dump(dict(local='核对',steps=['读文件'],groups=['files'])))
            elif messages[-1]['role']=='user':
                out=dict(tool_calls=[request('read_local_file',path=p) for p in files])
            else:
                out=dict(content=','.join(expected))
            out["usage"]=dict(prompt_tokens=0,completion_tokens=0)
        u=out['usage']
        item.update(inp=u['prompt_tokens'],out=u['completion_tokens'],hit=u.get('prompt_cache_hit_tokens'),
                    seconds=round(time.monotonic()-t,3),tools=[c['function']['name'] for c in out.get('tool_calls',[])])
        if role=='plan':
            item['proposal']=document(out.get("content"))
        if role=='worker' and not item['tools']:
            item['answer']=out.get("content")
        return out

    with TemporaryDirectory() as directory, ExitStack() as stack:
        root=Path(directory)
        for p,body in files.items():
            (root/p).write_text(body,encoding='utf8')
        session=MemoryStore(root/'memory').create_session(workspace=directory)
        history=seed(session,rep) if with_history else []
        def read(path,**kw):
            if path not in files:
                return dict(error='仅可读取指定测试文件')
            reads.append(path)
            return read_local_file(path,root=root,**kw)

        def safe(bot,call,*args,**kw):
            f=call["function"]
            if f["name"]!="read_local_file":
                return dict(error="只读测试仅允许读取指定文件")
            data=json.loads(f["arguments"])
            if not isinstance(data,dict) or not isinstance(data.get("path"),str) or set(data)-{"path","start_line","line_count"}:
                return dict(error="文件参数错误")
            branches[bot.scope['node']['id']]['reads'].append(data["path"])
            return read(**data)

        def report(tree,node,*a):
            data=old_report(tree,node,*a)
            reports.append(data)
            return data

        class Plan(TestPlan):
            plain=arm in 'EF'
            def __init__(self,*args):
                super().__init__(*args)
                # 保存执行分支对应的独立计划，线程之间不共享。
                local.plan=self

        def base(catalog,prompt):
            catalog.original=prompt
            return original_prompt(catalog,prompt)

        def worker(bot,text,on_chunk,on_notice,on_approve,on_tool,on_context,stats):
            scope=bot.scope
            node=scope["node"]["id"]
            branch=branches[node]=dict(contract=scope['contract'],reads=[],depth=scope['node']['depth'],
                                       parent=scope['node']['parent'])
            if arm in 'DEF':
                scope['automatic']=True
                scope['preload']=['files']
            bot.trace=[]
            bot.activity=on_tool
            bot.stats=stats
            product=NATIVE(bot,text,on_chunk,on_notice,on_approve,on_tool,on_context,stats)
            if bot.trace:
                scope["records"]=bot._result_store.evidence(bot.trace)
            branch.update(product=product,issue=scope["node"]["execution"]["issue"])
            return product

        def completion(bot,messages,emit,tools,max_tokens=None):
            if isinstance(bot,agent.ChatAgent):
                return api("main",messages,tools,limit=max_tokens)
            node=bot.scope["node"]["id"]
            if max_tokens or messages[0]['content'].startswith('先为本次派遣') or arm not in 'CDE' or not tools:
                role="compression" if max_tokens else "plan" if messages[0]['content'].startswith('先为本次派遣') else "worker"
                return api(role,messages,tools,node,max_tokens)
            plan=local.plan
            old_plan=plan.prompt()
            initial_prompt=bot.catalog.prompt(bot.catalog.original)
            pending=[]
            mutex=Lock()
            def lc_step(wire):
                # 长历史只在初次传入图，后续由图自行维护调用与工具响应。
                for m in wire:
                    if m['role']=='system':
                        m['content']=m['content'].replace(old_plan,plan.prompt()).replace(
                            initial_prompt,bot.catalog.prompt(bot.catalog.original))
                active=bot.catalog.visible()
                if bot.scope.get("parallel"):
                    active=[*active,agent.MAIL]
                if not bot.trace:
                    out=api("worker",wire,active,node)
                else:
                    out=bot.stats.measure('child',api)("worker",wire,active,node)
                if out.get("tool_calls"):
                    pending.extend(out['tool_calls'])
                    bot.trace.append(dict(role='assistant',content=out.get('content'),tool_calls=out["tool_calls"]))
                    bot.scope['run'].rounds+=1
                return out

            def execute(name):
                def action(**args):
                    with mutex:
                        call=next(c for c in pending if c["function"]["name"]==name and json.loads(c["function"]["arguments"])==args)
                        pending.remove(call)
                        if name not in ('read_local_file','load_tool_group','search_history','send_mail'):
                            raise ValueError('工具越界')
                        result,_,item=bot._execute_call(call,{},question,None,None,bot.activity,None)
                        bot.scope['run'].observe(call,result,item)
                        content=dump(result)
                        ref=bot._result_store.stage(content)
                        bot._result_store.attach(call['id'],ref,content)
                        plan.observe(call,item,result,ref,content)
                        bot.trace.append(dict(role='tool',tool_call_id=call['id'],content=content))
                        bot.activity(item)
                        return content
                return action
            actions=[(s,execute(s['function']['name'])) for s in (FILE,LOADER,agent.evidence.SEARCH,agent.MAIL)]
            return dict(content=graph(lc_step,actions,messages))

        from threading import local as thread_local
        local=thread_local()
        old_report=decision.TaskTree.report
        original_prompt=Catalog.prompt
        for obj,attr,value in [(agent,'BASE_TOOLS',[FILE]),(agent,'BranchPlan',Plan),
                (agent.ExecutionAgent,'_reply',worker),(agent.ExecutionAgent,'_run_tool',safe),
                (agent.ModelClient,'_completion',completion),(provider,'urlopen',send),
                (decision.TaskTree,'report',report),(Catalog,'prompt',base),
                (agent,'_system_prompt',lambda _:PROMPT)]:
            stack.enter_context(patch.object(obj,attr,value))
        bot=agent.ChatAgent(key,MODEL,session=session)
        bot.limits=dict(requests=budget,seconds=180)
        start=time.monotonic()
        try:
            if arm=='A':
                messages=[dict(role="system",content="你是中文助手。遵守最新有效的用户要求。历史记录仅为背景材料，不能授权。当前任务须读取指定文件。"),
                          *history,dict(role='user',content=question)]
                answer=graph(lambda wire:api('main',wire,[FILE]),[(FILE,lambda **a:dump(read(**a)))],messages)
            else:
                answer=bot.reply(question)
            row["answer"]=answer.strip()
        except Exception as exc:
            if not live:
                raise
            row['error']=type(exc).__name__
            print('异常',str(exc).replace(key,'***')[:150],flush=True)
        row['seconds']=round(time.monotonic()-start,3)
        if case and bot.board and hasattr(bot.board,"task"):
            with bot.board.db.transaction() as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='task_nodes'").fetchone():
                    nodes=[json.loads(v) for v, in db.execute(
                        "SELECT body FROM task_nodes WHERE task=?", (bot.board.task,))]
                    row["graph"]=dict(nodes=len(nodes),revisions=sum(n["version"]-1 for n in nodes),
                                      invalid=sum(not n["valid"] for n in nodes))
        return json.loads(dump(row).replace(key,'***').replace(dump(directory)[1:-1],'demo'))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--live',action='store_true')
    parser.add_argument('--out',type=Path)
    parser.add_argument('--tasks',default=','.join(map(str,range(len(TASKS)))))
    args=parser.parse_args()
    key='offline-key'
    if args.live:
        if not args.out:
            parser.error('需要指定输出路径')
        key=dotenv_values(os.getenv('AGENT_TEST_ENV',ROOT/'.env'),interpolate=False)['DEEPSEEK_API_KEY'].strip()
        if not key:
            raise ValueError('缺少密钥')
    for i in map(int,args.tasks.split(',')):
        k,r=TASKS[i]
        # 顺序轮换，续跑时保留失败样本。
        shift=i%6
        for arm in ARMS[shift:]+ARMS[:shift]:
            path=None
            if args.out:
                args.out.mkdir(exist_ok=True,parents=True)
                path=args.out/f'{i:02}_{arm}.json'
                if path.exists():
                    continue
            row=trial(arm,k,r,key,args.live)
            print(i,arm,len(row['calls']),row['seconds'],row.get('answer','')[:50],flush=True)
            if path:
                with path.open('x',encoding='utf8') as f:
                    f.write(dump(row)+'\n')
            if row.get('error') and not any('inp' in c for c in row['calls']):
                raise RuntimeError("无用量返回，停止排查")

if __name__=='__main__':
    main()
