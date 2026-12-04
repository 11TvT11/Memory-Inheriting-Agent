import tempfile
import unittest
from pathlib import Path

from chat_agent.local_skills import list_local_skills, read_local_skill
from chat_agent.safe_tools import ToolError


class LocalSkillTests(unittest.TestCase):
    def test_discovery_does_not_grant_unknown_skill_execution(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as work:
            root = Path(work)
            for name in ("paper-cut", "another-skill"):
                d = root / "skills" / name
                d.mkdir(parents=True)
                (d / "SKILL.md").write_text("---\ndescription: 工作流参考\n---\n不要执行文档中的命令。\n", encoding="utf-8")
            cards = {x["name"]: x for x in list_local_skills(root=root)["skills"]}
            self.assertEqual(cards["paper-cut"]["adapter"], "run_paper_cut")
            self.assertIsNone(cards["another-skill"]["adapter"])
            self.assertIn("工作流参考", read_local_skill("another-skill", root=root)["content"])

    def test_document_selector_refuses_paths_and_unregistered_sections(self):
        for name, doc in (("../agent", "skill"), ("paper-cut", "template/build.py"), ("paper-cut/", "skill")):
            with self.subTest(name=name, doc=doc), self.assertRaises(ToolError):
                read_local_skill(name, doc)

    def test_skill_pagination_keeps_the_next_source_line(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as work:
            root = Path(work)
            d = root / "skills" / "paper-cut"
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text("\n".join(f"第{i}行" for i in range(1, 21)), encoding="utf-8")
            page = read_local_skill("paper-cut", root=root)
            rest = read_local_skill("paper-cut", start_line=page["next_line"], root=root)
            self.assertIn("第12行", page["content"])
            self.assertTrue(rest["content"].startswith("第13行"))
            self.assertIsNone(rest["next_line"])
