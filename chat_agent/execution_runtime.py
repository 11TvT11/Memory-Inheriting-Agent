"""为一次性执行者连接事件、审批和检查点。模型不持有授权对象。"""
if __package__:
    from .provider import ChatError
else:
    from provider import ChatError


class ExecutionRuntime:
    def __init__(self, tree, board, checkpoint, on_tool, on_approve, on_context, on_notice):
        self.tree = tree
        self.board = board
        self.checkpoint = checkpoint
        self.on_tool = on_tool
        self.on_approve = on_approve
        self.on_context = on_context
        self.on_notice = on_notice

    def check_version(self):
        # 即使指正来自另一进程，也必须在下一次调用或批准后重新核对暂停状态。
        if self.board:
            task = next(t for t in self.board.read()["tasks"] if t["id"]==self.board.task)
            if task["status"]=="paused" or task["run"]!=self.board.run:
                raise ChatError("任务已暂停，请核对补充要求后再继续。")

    def execute(self, worker, node, text, stats):
        active, events = [], []
        tree = self.tree

        def activity(item):
            if item["phase"]=="start":
                self.check_version()
                active.append(tree.start(node,item["verb"]+" "+item["target"],"tool"))
            else:
                events.append(item)
                tree.finish(active.pop(),item["status"],item["detail"])
            if self.on_tool:
                self.on_tool(item)

        def approval(request):
            entry = tree.start(node,"审批 · "+request.action,"approval")
            accepted = self.on_approve(request) is True
            worker._check_cancelled()
            self.check_version()
            tree.finish(entry,"completed" if accepted else "skipped","已批准" if accepted else "未批准")
            return accepted

        try:
            progress = (lambda info: self.on_context(dict(info,executor=True))) if self.on_context else None
            product = worker._reply(text,None,self.on_notice,approval if self.on_approve else None,
                                    activity,progress,stats)
            return product, events
        except Exception:
            for pending in tree.nodes:
                if pending["parent"]==node["id"] and pending["status"]=="running":
                    tree.finish(pending,"failed","操作中断，请核对实际结果")
            tree.finish(node,"failed","执行中断")
            tree.finish(tree.root,"failed")
            self.checkpoint("执行中断")
            raise
