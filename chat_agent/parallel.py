"""只有第二层执行者能启动一批互不依赖的只读调查。"""
import json

if __package__:
    from . import decision, evidence
    from .branches import Batch
    from .execution_runtime import run_jobs
    from .safe_tools import clean_output
    from .task_run import TaskRun
else:
    import decision, evidence
    from branches import Batch
    from execution_runtime import run_jobs
    from safe_tools import clean_output
    from task_run import TaskRun


def capacity(scope):
    if (not scope or scope["node"]["depth"] != 2 or scope.get("parallel")
            or scope.get("forked") or scope.get("recovery") or "runtime" not in scope):
        return 0
    return min(3, scope["stats"].limits.get("parallel", 3), scope["run"].remaining - 1)


def investigate(parent, call, text):
    scope = parent.scope
    limit = capacity(scope)
    if limit < 2:
        return {"error":"当前分支不能继续派遣。"}
    try:
        data = json.loads(call["function"]["arguments"])
        tasks = data["objectives"]
        if (call.get("type") != "function" or set(data) != {"objectives"} or not isinstance(tasks, list)
                or not 2 <= len(tasks) <= limit
                or not all(isinstance(t, str) and 0 < len(t.strip()) <= 500 for t in tasks)
                or len({t.strip() for t in tasks}) != len(tasks)):
            raise ValueError
    except (TypeError, ValueError, KeyError, RecursionError):
        return {"error":"须一次提供两个或三个不同的独立只读目标。"}
    runtime, stats = scope["runtime"], scope["stats"]
    tree, board, run = scope["tree"], runtime.board, scope["run"]
    runtime.check_version()
    if board and board.changes(scope["consumed"]):
        return {"error":"用户已补充要求，先交回上级处理。"}
    scope["forked"] = True
    jobs = []
    for index, task in enumerate(tasks, 1):
        plan = dict(objective=clean_output(task.strip(), parent._api_key, 500), parallel_read="yes")
        node = tree.start(scope["node"], plan["objective"], "worker")
        node["peer"] = str(index)
        if board:
            board.progress(plan=plan, node=node["id"])
        jobs.append((plan, node))
    batch = Batch(jobs, parent._api_key, board, lambda alert: scope["wake"](alert, batch.peers))
    runtime.checkpoint("执行分支并行调查")
    budget = (run.remaining - 1) // len(jobs)

    def execute(job):
        plan, node = job
        peer = node["peer"]
        node["batch"] = batch.key
        instructions = dict(parent=scope["contract"], contract=plan, peer=peer, peers=batch.peers)
        child = type(parent)(parent._api_key, parent._model, parent._session, str(parent.workspace))
        child.cancelled = parent.cancelled
        child._volatile_results = parent._volatile_results
        child.scope = dict(scope, node=node, contract=plan, objective=plan["objective"],
                           batch=batch, peer=peer, history=False, workflow=None, automatic=True,
                           instructions=json.dumps(instructions, ensure_ascii=False),
                           parallel=True, readonly=True, goal_update=False, journal=None,
                           previous=list(scope["previous"]), run=TaskRun(run.max_rounds,budget,0),
                           digest_limit=0, counters={"digests":0}, facts={}, seen_reads=set())
        product, events = runtime.execute(child,node,text,stats)
        alert = decision.reconsider(product,child.scope["records"])
        if alert:
            batch.reconsider(peer,alert)
        return child, product, events

    # 按提交顺序归档，不将同伴通信和工具原文拼进主决策输入。
    results = list(run_jobs(jobs, execute, True))
    reports, sources = [], []
    for child, product, events in results:
        sub = child.scope
        node, usage = sub["node"], sub["run"]
        run.remaining -= usage.calls
        run.calls += usage.calls
        run.rounds += usage.rounds
        records, refs = evidence.archive(sub["records"],node["id"],scope["number"],str(parent.workspace))
        scope["previous"].extend(records)
        scope["stores"].append(child._result_store)
        report = tree.report(node, product, events, refs, records)
        scope["graph"].conclude(sub, report, events)
        if report["status"] == "completed":
            scope.setdefault("facts", {}).update(sub["facts"])
            key = "result:" + node["id"]
            if scope["graph"].graph.get(key):
                scope.setdefault("subresults", []).append(key)
            for record in records:
                source = record.get("source", {})
                if source.get("kind") == "file" and record.get("result_id") in refs:
                    sources.append(dict(path=source["path"], ref=record["result_id"]))
        if board:
            board.progress(report=report, node=node["id"], branch=node)
        reports.append(report)
    runtime.checkpoint("并行调查完成")
    result = dict(reports=reports, paused=batch.paused.is_set(), sources=sources)
    if batch.paused.is_set() or any(r["status"] != "completed" for r in reports):
        result["error"] = "部分调查尚未核实，请核对各项状态。"
    return result
