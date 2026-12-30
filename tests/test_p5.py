"""用可重复的模型替身检验分支继承、协作和用户反馈。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from chat_agent.agent import ChatAgent, ExecutionAgent
from chat_agent.branches import BranchContext, Batch
from chat_agent.context_manager import WorkingContext
from chat_agent.memory import MemoryStore, Snapshot
from chat_agent.experience import Experience
from chat_agent.task_board import TaskBoard
from test_agent import named_call
from test_decision import dispatch, call


class BranchTests(unittest.TestCase):
    def setUp(self):
        folder=TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.session=MemoryStore(self.root/"memory").create_session(workspace=str(self.root))
        self.agent=ChatAgent("test-key",session=self.session)
        self.board=TaskBoard(self.session,self.root)

    def test_inherit_distant_premise(self):
        with patch.object(self.agent,"_completion",return_value={"content":"了解"}):
            for text in ["放弃乙方案的唯一原因是月费500元","其他讨论","进度","下一步"]:
                self.agent.reply(text)
        with patch.object(self.agent,"_completion",side_effect=[dispatch("调查甲方案"),{"content":"重新比较"}]), \
                patch.object(ExecutionAgent,"_completion",return_value={"content":"乙已免费"}) as worker:
            self.agent.reply("请调查甲方案")
        self.assertIn("月费500元",str(worker.call_args.args[0]))
        self.assertNotIn("dispatch_task",str(worker.call_args.args[2]))

    def test_branch_compaction_cannot_write_parent(self):
        turns=[(i,[dict(role="user",content="原因是月费"+"历史"*1800),
                   dict(role="assistant",content="知道了")]) for i in range(1,5)]
        parent=Snapshot("不修改资料","先前结论",0,turns)
        before=repr(parent)
        def summarize(messages,*args,**kwargs):
            self.assertIn("调查成本",str(messages))
            return {"content":"因为月费放弃乙"}
        context=BranchContext(self.session,"test-key",summarize,6000,30)
        context.objective="调查成本"
        with patch.object(self.session,"compact",side_effect=AssertionError("不允许写回")):
            fork=context.inherit(parent,parent.goal)
            view,messages=context.prepare_context(fork,[dict(role="user",content="继续")],[],"执行",WorkingContext())
        self.assertGreater(view.compacted_through,0)
        self.assertIn("因为月费放弃乙",str(messages))
        self.assertEqual(before,repr(parent))
        self.assertEqual(self.session.snapshot().last_turn,0)

    def test_mail_at_next_boundary_only(self):
        sent=Event()
        def worker(bot,messages,emit,tools,max_tokens=None):
            if not bot.scope["parallel"]:
                if messages[-1]["role"]=="user":
                    return call("parallel_read_tasks", objectives=["A","B"])
                return {"content":"已汇总"}
            self.assertNotIn("parallel_read_tasks",[t["function"]["name"] for t in tools])
            if bot.scope["peer"]=="1":
                if messages[-1]["role"]=="user":
                    return call("send_mail",to="2",body="内部线索甲")
                self.assertIn("queued",str(messages))
                sent.set()
            elif messages[-1]["role"]=="user":
                self.assertTrue(sent.wait(5))
                return call("load_tool_group",groups=["files"])
            else:
                self.assertIn("内部线索甲",str(messages))
            return {"content":"已核对"}
        with patch.object(ExecutionAgent,"_completion",worker),patch.object(
                self.agent,"_completion",side_effect=[dispatch("合并目标"),{"content":"完成"}]) as main:
            self.agent.reply("调查")
        self.assertNotIn("内部线索甲",str(main.call_args_list))
        self.assertNotIn("内部线索甲",str(self.session.snapshot()))
        self.assertEqual(self.board.read()["tasks"][0]["messages"][0]["body"],"内部线索甲")

    def test_wake_while_peer_waits_and_stop_next_call(self):
        release=Event()
        def worker(bot,messages,emit,tools,max_tokens=None):
            if not bot.scope["parallel"]:
                if messages[-1]["role"]=="user":
                    return call("parallel_read_tasks", objectives=["A","B"])
                return {"content":"已汇总"}
            self.assertNotIn("parallel_read_tasks",[t["function"]["name"] for t in tools])
            if bot.scope["peer"]=="2":
                return {"content":'{"status":"reconsider","summary":"乙方案已免费"}'}
            self.assertTrue(release.wait(5))
            self.assertTrue(bot.scope["batch"].paused.wait(5))
            return call("read_local_file",path="not-requested.txt")
        def main(messages,emit,tools):
            if not tools and not release.is_set():
                self.assertIn("乙方案已免费",str(messages))
                release.set()
                return {"content":"PAUSE"}
            if not release.is_set():
                return dispatch("合并目标")
            return {"content":"重新评估"}
        with patch.object(ExecutionAgent,"_completion",worker),patch.object(
                self.agent,"_completion",side_effect=main) as parent,patch.object(ExecutionAgent,"_run_tool") as tool:
            self.assertEqual(self.agent.reply("调查"),"重新评估")
        self.assertEqual(parent.call_count,3)
        tool.assert_not_called()
        self.assertEqual(self.board.read()["tasks"][0]["messages"][0]["kind"],"alert")

    def test_feedback_does_not_change_statistics(self):
        library=Experience(self.session,self.root)
        library.edit(dict(action="teach",role="execution",scene="files",text="核对文件来源"))
        item=library.list()[0]
        self.assertFalse(library.hints("decision","文件"))
        for vote in ("down","down","up"):
            library.edit(dict(action=vote,id=item["id"]))
            self.assertEqual(bool(library.hints("execution","文件")),vote=="up")
        self.assertEqual(library.list()[0]["failure"],0)

    def test_worker_cannot_change_global_goal_without_delegation(self):
        with patch.object(self.agent,"_completion",side_effect=[dispatch(),{"content":"已核对"}]), \
                patch.object(ExecutionAgent,"_completion",side_effect=[
                    call("save_session_goal",goal="意外覆盖"),{"content":"已拒绝"}]) as child:
            self.agent.reply("调查费用")
        self.assertIn("没有获得",str(child.call_args))
        self.assertNotIn("意外覆盖",self.session.snapshot().goal)

    def test_graph_invalidates_descendants_only(self):
        path=self.root/"plan.txt"
        path.write_text("付费",encoding="utf8")
        for i in range(1,5):
            plan=named_call("x","dispatch_task",objective="成本",depends_on=str(i-1) if i in (2,3) else "",
                            rationale="账单依据")
            results=[{"content":"已调查"}]
            if i==1:
                results.insert(0,call("read_local_file",path=path.name))
            with patch.object(self.agent,"_completion",side_effect=[{"tool_calls":[plan]},{"content":"完成"}]), \
                    patch.object(ExecutionAgent,"_completion",side_effect=results):
                self.agent.reply("核对成本"+str(i))
        self.assertEqual([item["turn"] for item in self.board.db.lineage("3")],[3,2,1])
        path.write_text("免费",encoding="utf8")
        self.assertEqual(self.board.db.stale(self.root,"test-key"),{1,2,3})

    def test_mail_cannot_cross_batch(self):
        jobs=[({"objective":v},None) for v in ("甲","乙","丙")]
        a,b=[Batch(jobs,"test-key",None,lambda _:False) for _ in range(2)]
        self.assertIn("error",a.mail("1",'{"to":"4","body":"跨批"}'))
        for _ in range(3):
            a.mail("1",'{"to":"all","body":"广播"}')
        self.assertEqual(len(a.messages("2")),3)
        self.assertEqual(a.messages("1"),[])
        self.assertEqual(b.messages("2"),[])
        self.assertIn("error",a.mail("1",'{"to":"3","body":"超限"}'))

    def test_resume_uses_scoped_prior_branch_without_replaying_actions(self):
        with patch.object(self.agent,"_completion",side_effect=[dispatch("核对账单"),{"content":"已收到"}]), \
                patch.object(ExecutionAgent,"_completion",return_value={"content":"上次检查到收费异常"}):
            self.agent.reply("核实账单")
        node=self.board.read()["tasks"][0]["plan"][0]["node"]
        with patch.object(self.agent,"_completion",return_value={"content":"完成"}), \
                patch.object(ExecutionAgent,"_completion",return_value={"content":"重新核对"}) as child:
            self.agent.reply("继续分支 #"+node+" 只读核对")
        self.assertIn("上次检查到收费异常",child.call_args.args[0][0]["content"])
        self.assertIn("只读核对",child.call_args.args[0][-1]["content"])
        self.assertEqual(self.board.db.lineage("2")[0]["sources"],[1])
