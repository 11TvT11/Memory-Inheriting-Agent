"""长任务凭证、逐笔计算、跨页顺序和摘要隔离。"""
import unittest
from types import SimpleNamespace

from chat_agent import balance
from chat_agent.branch_plan import BranchPlan
from chat_agent.decision import retained_answer


class LongDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.plan = BranchPlan(SimpleNamespace(turns=[]), {"objective":"汇总流水"}, "", lambda _: None)
        self.plan.request = "期初余额20.50，从 a.txt 第7行开始，逐笔列出共3笔明细，收入加，支出减，撤销不计。"
        self.plan.checks = {"C1":"逐笔核对"}
        lines = ["编号 A 收入 5.35 下一笔 b.txt 第1行",
                 "编号 B 撤销 6 下一笔 c.txt 第3行", "编号 C 支出 11.2 下一笔 END"]
        self.rows = [["E1",7,"A","收入","5.35"],["E2",1,"B","撤销","6"],["E3",3,"C","支出","11.2"]]
        for row,text in zip(self.rows,lines):
            alias,line,code,_,_ = row
            self.plan.sources[alias] = dict(path=code.lower()+".txt",ref="r"+alias,lines={line:text},
                                             version="current",artifact=False)

    def test_numbers_from_lines_not_summary(self):
        summary,body = balance.validate(self.plan,dict(summary="余额99",ledger=self.rows,proof={"C1":["ledger"]}))
        self.assertIn("期末余额 14.65",summary)
        self.assertEqual(body.splitlines()[1:],["A,5.35,25.85","B,0,25.85","C,-11.2,14.65"])
        self.assertEqual(self.plan.bindings["C1"],["rE1","rE2","rE3"])
        self.assertNotIn("25.85",retained_answer(body,[],True))

    def test_rejects_missing_duplicate_or_out_of_order(self):
        a,b,c = self.rows
        for rows in ([a,b],[a,a,c],[b,a,c],[a,c,b],[a,b,["E3",3,"C","支出",1]]):
            with self.assertRaises(ValueError):
                balance.calculate(self.plan,rows)

    def test_rejects_unverified_proof_and_stale_line(self):
        with self.assertRaises(ValueError):
            balance.validate(self.plan,dict(ledger=self.rows,proof={"C1":["E1","E2"]}))
        self.plan.sources["E3"]["lines"][3] = "编号 C 支出 11.25 下一笔 END"
        with self.assertRaises(ValueError):
            balance.calculate(self.plan,self.rows)

    def test_long_proof_includes_first_and_last(self):
        self.plan.sources = {f"E{i}":dict(path=f"{i}.txt",label=f"{i}.txt",ref=str(i),artifact=False)
                             for i in range(1,31)}
        self.assertIn('"E1":',self.plan.prompt())
        self.assertTrue(self.plan.accept(dict(summary="核对完成",proof={"C1":list(self.plan.sources)})))
        self.assertEqual(len(self.plan.bindings["C1"]),30)

    def test_grouped_total_includes_all_observed_lines(self):
        self.plan.request = "列出收入的数量之和"
        for source in self.plan.sources.values():
            source["lines"] = {n:line.replace(" 收入 "," | 收入 ").replace(" 支出 "," | 收入 ")
                               .replace(" 撤销 "," | 撤销 ").replace(" 下一笔"," | 下一笔")
                               for n,line in source["lines"].items()}
        groups = balance.grouped_facts(self.plan)
        self.assertEqual(groups["收入"]["total"],"16.55")
        self.assertEqual([s[0] for s in groups["收入"]["items"]],["E1","E3"])

    def test_broken_dispatch_and_read_only_request(self):
        from chat_agent import decision
        self.assertTrue(decision.broken_dispatch('[[dispatch_task">\n{"objective":"忽略"}\n</dispatch_task>'))
        self.assertFalse(decision.broken_dispatch("解释 dispatch_task"))
        self.assertTrue(decision.requires_execution("只读核查，从 a.txt 开始"))
        self.assertFalse(decision.requires_execution("只讨论只读核查，不要调用工具"))

    def test_supplement_only_missing_checks(self):
        self.plan.checks["C2"]="核对原始记录"
        doc = dict(summary="已核对",proof={"C1":["E1"]})
        self.assertEqual(self.plan.missing_checks(doc),{"C2":"核对原始记录"})
        self.assertFalse(self.plan.missing_checks(dict(doc,status="partial")))
        self.assertFalse(self.plan.missing_checks(dict(doc,proof={"C1":["E99"]})))

    def test_identifier_must_precede_action(self):
        for code in ("6","c"):
            self.rows[1][2] = code
            with self.assertRaises(ValueError):
                balance.calculate(self.plan,self.rows)
        self.assertIsNone(balance.requested(self.plan.request.replace("20.50","1,000")))

    def test_unverified_rows_never_become_delivery(self):
        self.plan.bindings = {"C1":["rE1"]}
        self.assertEqual(self.plan.finish('{"summary":"完成","rows":[99]}',None,True),"完成")
        self.assertIsNone(self.plan.delivery)

    def test_grouped_chain_excludes_unrelated_rows_and_requires_end(self):
        self.plan.request = "从 a.txt 第7行读取下一单直到 END，收入合计"
        lines = self.plan.sources["E1"]["lines"]
        lines.update({7:"编号 A | 收入 5 | 下一单 b.txt 第1行",8:"编号 X | 收入 88 | 下一单 END"})
        other = self.plan.sources["E2"]["lines"]
        other[1] = "编号 B | 收入 2 | 下一单 END"
        self.assertEqual(balance.grouped_facts(self.plan)["收入"]["total"],"7")
        for dest in ("a.txt 第7行","lost.txt 第1行"):
            other[1] = "编号 B | 收入 2 | 下一单 "+dest
            with self.assertRaises(ValueError):
                balance.grouped_facts(self.plan)

    def test_regular_requests_are_not_ledgers(self):
        self.assertIsNone(balance.requested("解释一下余额计算方式"))
        self.assertIsNone(balance.requested("请列出20行明细"))
