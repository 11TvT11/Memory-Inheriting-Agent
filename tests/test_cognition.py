"""跨层知识修订、依赖清理、检索预算及权限隔离。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from chat_agent.cognition import Cognition, Conflict, key_for
from chat_agent.memory import MemoryStore, Snapshot
from chat_agent.selection import Selection
from chat_agent.task_graph import TaskGraph
from chat_agent.task_board import TaskBoard


class CognitionTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.session = MemoryStore(self.root/"sessions").create_session(workspace=folder.name)
        self.board = TaskBoard(self.session, self.root, "private-secret")
        self.board.start("a"*32,"蓝桥采购",None)
        self.task = TaskGraph(self.board,self.root,"蓝桥采购")
        self.cog = Cognition(self.board)
        self.snapshot = Snapshot("", "", 0, [])

    def graph(self):
        data = Selection(self.task.graph,"chain:price.txt")
        for k,price in [("X",35),("Y",10),("Z",54)]:
            self.task.graph.put(k,"fact",k)
            data.append(k,(k,"家具",price),k)
        data.limit("X","家具",40)
        data.exclude("Y",[])
        data.evaluate()
        self.task.graph.put("result:report","conclusion",dict(summary="旧清单",refs=["r1"]),
                            ["chain:price.txt:selection"])
        self.task.save()
        self.board.progress(status="completed",turn=1)

    def node(self, ending):
        return next(n for n in self.cog.view()["nodes"] if n["id"].endswith(ending))

    def change(self,node,action,text=""):
        self.cog.edit(dict(action=action,id=node["id"],version=node["revision"],
                           revision=node.get("review",0) if node["id"].startswith("t:") else node["revision"],text=text))

    def test_recalculate_then_remove_unprovable_descendants(self):
        self.graph()
        initial=self.node(":limit")
        self.change(initial,"edit","家具 · 上限 30")
        self.assertEqual(self.node(":selection")["text"],"入选 1 项 · Y")
        self.assertEqual(self.node(":X:accepted")["text"],"X · 排除")
        self.assertFalse(any("result:report" in n["id"] for n in self.cog.view()["nodes"]))
        with self.assertRaises(Conflict):
            self.change(initial,"deny")
        self.change(self.node(":limit"),"edit","家具 · 上限 60")
        self.assertEqual(self.node(":selection")["text"],"入选 3 项 · X、Y、Z")
        self.assertNotIn("入选 1 项",str([n["text"] for n in self.cog.view()["knowledge"]]))
        self.change(self.node(":limit"),"edit","新规则尚未确定")
        self.assertFalse(any(n["id"].endswith(":selection") for n in self.cog.view()["nodes"]))
        self.assertEqual(self.node(":item:X")["text"],"X · 家具 · 35")
        self.assertNotIn("入选 3 项",str([n["text"] for n in self.cog.view()["knowledge"]]))

    def test_stale_edit_cannot_replace_new_version_or_history(self):
        self.cog.edit(dict(id="",action="add",text="旧版偏好"))
        old = self.cog.view()["knowledge"][0]
        self.change(old,"edit","新版偏好")
        with self.assertRaises(Conflict):
            self.change(old,"edit","过期提交")
        current, = self.cog.view()["knowledge"]
        self.assertEqual((current["revision"],current["text"]),(2,"新版偏好"))
        with self.board.db.transaction() as db:
            history, = db.execute("SELECT body FROM knowledge_history WHERE id=?", (old["id"],))
            self.assertIn("旧版偏好",history[0])

    def test_confirm_recomputed_selection_uses_current_text(self):
        self.graph()
        previous = self.node(":selection")
        self.change(self.node(":limit"),"edit","家具 · 上限 30")
        with self.assertRaises(Conflict):
            self.change(previous,"edit","旧页面的清单")
        self.change(self.node(":selection"),"confirm")
        self.change(self.node(":limit"),"edit","家具 · 上限 60")
        self.change(self.node(":selection"),"confirm")
        linked = next(r for r in self.cog.view()["knowledge"] if r["source"].endswith(":selection"))
        self.assertEqual(linked["text"],"入选 3 项 · X、Y、Z")

    def test_edit_during_request_masks_reply_from_previous_version(self):
        self.graph()
        self.change(self.node(":limit"),"edit","家具 · 上限 30")
        self.cog.project(self.snapshot,"家具上限",set())
        self.change(self.node(":limit"),"edit","家具 · 上限 60")
        self.cog.capture(2,"家具上限","旧回答",[],[],[])
        snapshot = Snapshot("","",0,[(2,[dict(role="assistant",content="旧回答")])])
        masked, notes = self.cog.project(snapshot,"家具上限",set())
        self.assertNotIn("旧回答",str(masked))
        self.assertIn("上限 60",str(notes))

    def test_negative_and_false_are_different(self):
        self.graph()
        self.change(self.node(":X:accepted"),"edit","X · 排除")
        self.assertEqual(self.node(":selection")["text"],"入选 1 项 · Y")
        self.change(self.node(":item:Y"),"deny")
        keys=[r["id"] for r in self.cog.view()["nodes"]]
        self.assertIn(key_for(self.board.task,"chain:price.txt:item:X:accepted"),keys)
        self.assertFalse(any(k.endswith(":selection") for k in keys))

    def test_explicit_user_decision_and_pending_model_output(self):
        self.cog.capture(1,"山茶计划我决定使用铁杉。","好",[],[],[])
        self.cog.capture(2,"核查材料","北极星", [dict(objective="检查 sky.txt",depends_on="1")],
                         [dict(evidence_ids=["ref001"])],[])
        self.assertEqual(self.cog.project(self.snapshot,"sky.txt",set())[1],[])
        candidate=next(n for n in self.cog.view()["knowledge"] if n["turn"]==2)
        self.change(candidate,"confirm")
        self.assertIn("北极星",str(self.cog.project(self.snapshot,"sky.txt",set())[1]))
        self.assertEqual(self.cog.project(self.snapshot,"sky.txt",{2})[1],[])
        self.cog.capture(3,"核查下游","蓝色", [dict(objective="检查 sea.txt",depends_on="2")],
                         [dict(evidence_ids=["ref002"])],[])
        self.cog.capture(4,"红叶我偏好绿色。","好",[],[],[])
        self.change(next(n for n in self.cog.view()["knowledge"] if n["turn"]==1),"edit","山茶计划改为白杨")
        self.assertEqual(sorted(n["turn"] for n in self.cog.view()["knowledge"]),[1,4])
        self.assertEqual(self.cog.project(self.snapshot,"山茶计划",set())[1],["山茶计划改为白杨"])

    def test_corrections_mask_dependent_answers_and_summary(self):
        self.cog.capture(1,"云雀我决定采用红杉","好的",[],[],[])
        self.cog.project(self.snapshot,"云雀",set())
        self.cog.capture(2,"云雀","红杉",[],[],[])
        self.change(self.cog.view()["knowledge"][0],"deny")
        snapshot=Snapshot("","云雀计划选红杉。其他业务正常。",1,[(2,[dict(role="user",content="云雀"),
                                       dict(role="assistant",content="红杉")])])
        masked,notes=self.cog.project(snapshot,"云雀",set())
        self.assertEqual(notes,[])
        self.assertNotIn("红杉",str(masked))
        self.assertIn("其他业务正常",masked.summary)

    def test_user_only_scoping_and_limits(self):
        for i in range(6):
            self.cog.edit(dict(id="",action="add",text="空港偏好"+str(i)))
        self.assertEqual(len(self.cog.project(self.snapshot,"空港",set())[1]),3)
        self.assertEqual(self.cog.project(self.snapshot,"无关内容",set())[1],[])
        with self.assertRaises(ValueError):
            self.cog.edit(dict(id="",action="add",text="private-secret"))
        other=TaskBoard(self.session,self.root/"other")
        self.assertEqual(Cognition(other).view()["knowledge"],[])
        self.cog.capture(2,"如果我决定放弃，会怎样？","测试",[],[],[])
        self.assertEqual(len(self.cog.view()["knowledge"]),6)


    def test_two_hop_memory_and_retraction(self):
        def add(text,parent=None):
            data=dict(action="add",id="",text=text)
            if parent:
                data.update(parent=parent["id"],parent_revision=parent["revision"])
            self.cog.edit(data)
            return self.cog.view()["knowledge"][-1]
        first=add("内网必须离线工作")
        second=add("云杉支持离线部署",first)
        add("北辰采用云杉",second)
        notes=self.cog.project(self.snapshot,"北辰的原因是什么",set())[1]
        self.assertIn(first["text"],notes)
        self.change(first,"edit","网络策略调整。云杉支持离线部署")
        self.assertEqual(len(self.cog.view()["knowledge"]),3)
        self.change(self.cog.view()["knowledge"][0],"edit","不再支持离线部署")
        self.assertEqual(len(self.cog.view()["knowledge"]),1)

    def test_edit_long_projection_updates_rule(self):
        self.graph()
        self.change(self.node(":limit"),"edit","家具 · 上限 30")
        linked=next(r for r in self.cog.view()["knowledge"] if r["source"].endswith(":limit"))
        self.change(linked,"edit","家具 · 上限 55")
        self.assertEqual(self.node(":limit")["text"],"家具 · 上限 55")
        self.assertEqual(self.node(":selection")["text"],"入选 3 项 · X、Y、Z")
