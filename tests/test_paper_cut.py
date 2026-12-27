import json
import os
import shutil
import stat
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from chat_agent import paper_cut as pc
from chat_agent.safe_tools import Approval, ToolError


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def png(width, height):
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", width, height)


class PaperCutTests(unittest.TestCase):
    def setUp(self):
        # Windows 上的 Python 3.12 会为 TemporaryDirectory 设置严格的访问控制列表。
        # 此处创建普通测试目录，让各项受测操作都能访问测试文件。
        import shutil
        import uuid
        self.root = Path.cwd() / ("paper-cut-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        template = self.root / pc.SKILL / "template"
        (template / "stock").mkdir(parents=True)
        for name in pc.TEMPLATE_NAMES:
            (template / name).write_text("test fixture", encoding="utf-8")
        write_json(template / "stock.json", {"shared": {"desk": {"src": "Desk.png"}}})
        (template / "stock/Desk.png").write_bytes(png(48, 48))
        self.generator = self.root / pc.SKILL / "examples/make_demo.py"
        self.generator.parent.mkdir()
        self.generator.write_text("synthetic fixture", encoding="utf-8")
        self.brief = "imports/event/brief.json"
        self.brief_file = self.root / self.brief
        self.make_brief(self.brief_file.parent)
        self.resources = {key: self.root / key for key in (
            "python", "node", "gsap", "ffmpeg", "ffprobe", "hyperframes_cli", "browser", "fonts",
        )}
        self.resources["gsap"].write_text("GSAP fixture", encoding="utf-8")
        patcher = patch.object(pc, "_resources", return_value=self.resources)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_scratch_creation_reports_a_stall_instead_of_hanging(self):
        import time

        with patch.object(pc.os, "mkdir", side_effect=lambda path: time.sleep(3)):
            started = time.monotonic()
            with self.assertRaisesRegex(pc._Blocked, "超过 0.2 秒没有返回"):
                pc._scratch_dir(self.root, "probe-", timeout=0.2)
            self.assertLess(time.monotonic() - started, 2.5)

    def test_scratch_creation_reports_a_permission_error(self):
        with patch.object(pc.os, "mkdir", side_effect=PermissionError("拒绝访问")):
            with self.assertRaisesRegex(pc._Blocked, "无法创建目录"):
                pc._scratch_dir(self.root, "probe-", timeout=2)

    def test_existing_output_directory_is_reused_instead_of_failing(self):
        first = pc._output_dir(self.root)
        second = pc._output_dir(self.root)
        self.assertEqual(first, second)
        self.assertTrue(first.is_dir())

    def test_job_outside_the_workspace_is_found_and_reported_absolutely(self):
        app = Path(tempfile.mkdtemp(dir=Path.cwd()))
        self.addCleanup(shutil.rmtree, app, True)
        job = app / pc.JOBS / ("a" * 32)
        (job / "project").mkdir(parents=True)
        record = {"schema": 1, "job_id": "a" * 32, "synthetic": False, "frames": 540, "manifest": {}}
        with patch.object(pc, "PROJECT_ROOT", app):
            self.assertEqual(pc._job_base(self.root, "a" * 32), job)
            presented = pc._present("build", "built", record, root=self.root)
        self.assertEqual(presented["project_path"], str(job / "project"))
        self.assertIsNone(pc._job_base(self.root, "b" * 32))

    @staticmethod
    def make_brief(directory):
        directory.mkdir(parents=True)
        (directory / "photo.png").write_bytes(png(48, 48))
        data = {"version": 1, "axes": [{}] * 6, "teams": [{"id": "ONE", "logo": "photo.png"}],
                "selectedTeams": ["ONE"], "players": [
                    {"team": "ONE", "compRank": i + 1, "vals": [4 - i] * 6, "portrait": "photo.png"}
                    for i in range(4)], "audio": None}
        write_json(directory / "brief.json", data)
        return data

    def call(self, action, **kwargs):
        return pc.run_paper_cut(action, root=self.root, **kwargs)

    def fake_runner(self, stage, argv, cwd, env, scratch, secret):
        if stage == "demo_input":
            self.assertEqual(Path(argv[-2]).name, "make_demo.py")
            self.make_brief(Path(argv[-1]))
        if stage == "preflight":
            self.assertTrue(Path(argv[-3]).is_file())
            return b"Preflight OK: 4 rendered players, 6 shots, 504 frames; no output written.\n"
        if stage == "build":
            self.assertEqual(Path(argv[-5]).name, "build.py")
            self.assertTrue(Path(argv[-4]).is_file())
            project = Path(argv[-3])
            (project / "assets").mkdir(parents=True)
            for name in ("index.html", "hyperframes.json", "assets/provenance.json", "verify.cjs",
                         "radar-paper.js", "choreography.js"):
                (project / name).write_text("test fixture", encoding="utf-8")
            (project / "event.js").write_bytes(b"window.PAPER_EVENT={};\n")
            (project / "assets/layers.js").write_bytes(b"window.DRGPaperArt={};\n")
            (project / "cover.png").write_bytes(png(2560, 1440))
            (project / "cover-thumb.png").write_bytes(png(320, 180))
        if stage == "geometry":
            self.assertEqual(Path(argv[-1]), cwd / "verify.cjs")
            write_json(cwd / "qa-plan.json", {"fps": 30, "frames": 504, "motion": [{}]})
        if stage == "render":
            self.assertEqual(tuple(argv[2:]), pc.RENDER_ARGS)
            self.assertFalse((cwd / "paper-cut.mp4").exists())
            (cwd / "paper-cut.mp4").write_bytes(b"candidate video")
        if stage == "ffprobe":
            self.assertIn("-count_frames", argv)
            return b'{"streams":[{"width":1920,"height":1080,"avg_frame_rate":"30/1","nb_read_frames":"504"}],"format":{"format_name":"mov,mp4"}}'
        return b""

    def create_job(self, approved=True):
        approval = Mock(return_value=approved)
        with patch.object(pc, "_run", side_effect=self.fake_runner) as process:
            result = self.call("demo", approve=approval)
        return result, approval, process

    def test_status_discovers_without_execution_or_consent(self):
        approval = Mock()
        with patch.object(pc, "_run") as process:
            self.assertEqual(self.call("status", approve=approval)["status"], "ready")
            self.resources["hyperframes_cli"] = None
            report = self.call("status", approve=approval)
        self.assertEqual(report["missing"]["render"], ["hyperframes_cli"])
        self.assertEqual(report["missing"]["build"], [])
        process.assert_not_called()
        approval.assert_not_called()
        self.assertFalse((self.root / "outputs").exists())

    def test_status_uses_shipped_templates_when_the_workspace_has_no_skills_folder(self):
        workspace = Path.cwd() / f"tmpws_{os.urandom(4).hex()}"
        workspace.mkdir()
        self.addCleanup(shutil.rmtree, workspace)
        (workspace / "队伍").mkdir()
        # 用测试模板模拟应用安装目录，避免依赖本机未纳入版本控制的技能文件。
        with patch.object(pc, "PROJECT_ROOT", self.root), patch.object(pc, "_run") as process:
            report = pc.run_paper_cut("status", root=workspace)
        self.assertEqual(report["status"], "ready", report)
        process.assert_not_called()
        self.assertFalse((workspace / "outputs").exists())

    def test_tool_schema_and_invalid_arguments(self):
        spec = pc.PAPER_CUT_TOOL["function"]
        self.assertEqual(spec["name"], "run_paper_cut")
        self.assertEqual(set(spec["parameters"]["properties"]), {"action", "brief", "job_id", "output", "assets"})
        for action, kwargs in (("shell", {}), ("demo", {"brief": self.brief}),
                               ("demo", {"output": "out"}),
                               ("build", {"brief": "examples/other.json"}),
                               ("build", {"brief": "../brief.json"}),
                               ("build", {"brief": "brief.json"}),
                               ("render", {"job_id": "A" * 32}), ("render", {"job_id": "../project"}),
                               ("render", {"job_id": "A" * 32, "output": "C:/out"}),
                               ("render", {"job_id": "A" * 32, "output": "../out"}),
                               ("preflight", {"brief": r"imports\event\brief.json"})):
            with self.subTest(action=action, kwargs=kwargs), self.assertRaises(ToolError):
                self.call(action, **kwargs)
        missing = self.call("build", brief="examples/brief.json")
        self.assertEqual(missing["status"], "blocked")

    def test_assets_can_be_resolved_from_a_separate_workspace_folder(self):
        materials = self.root / "队伍/2026/晋升赛"
        (materials / "portraits/DRG").mkdir(parents=True)
        (materials / "portraits/DRG/one.png").write_bytes(png(48, 48))
        (materials / "logos").mkdir()
        (materials / "logos/DRG.png").write_bytes(png(48, 48))
        work = self.root / "work"
        work.mkdir()
        data = {"version": 1, "axes": [{}] * 6,
                "teams": [{"id": "DRG", "logo": "logos/DRG.png"}],
                "selectedTeams": ["DRG"], "audio": None,
                "players": [{"team": "DRG", "compRank": i + 1, "vals": [4 - i] * 6,
                             "portrait": "portraits/DRG/one.png"} for i in range(4)]}
        write_json(work / "brief.json", data)
        with patch.object(pc, "_run", side_effect=self.fake_runner):
            result = self.call("preflight", brief="work/brief.json", assets="队伍/2026/晋升赛",
                               approve=Mock(return_value=True))
        self.assertEqual(result["status"], "preflight_ok", result)
        with self.assertRaises(ToolError):
            self.call("preflight", brief="work/brief.json", assets="missing-dir", approve=Mock())

    def test_brief_can_live_in_any_workspace_folder_not_only_imports(self):
        directory = self.root / "2-1/2026/晋升赛"
        self.make_brief(directory)
        with patch.object(pc, "_run", side_effect=self.fake_runner):
            result = self.call("preflight", brief="2-1/2026/晋升赛/brief.json", approve=Mock(return_value=True))
        self.assertEqual(result["status"], "preflight_ok", result)
        self.assertEqual(result["brief"], "2-1/2026/晋升赛/brief.json")

    def test_render_can_deliver_the_verified_video_into_a_chosen_folder(self):
        built, _, _ = self.create_job()
        job_id = built["job_id"]
        with patch.object(pc, "_run", side_effect=self.fake_runner):
            rendered = self.call("render", job_id=job_id, output="2-1/2026/晋升赛/test",
                                 approve=Mock(return_value=True))
        self.assertEqual(rendered["status"], "rendered", rendered)
        self.assertEqual(rendered["delivered"], "2-1/2026/晋升赛/test/paper-cut.mp4")
        video = self.root / rendered["delivered"]
        self.assertEqual(video.read_bytes(), b"candidate video")
        with patch.object(pc, "_run", side_effect=self.fake_runner):
            again = self.call("render", job_id=job_id, output="2-1/2026/晋升赛/test",
                              approve=Mock(return_value=True))
        self.assertEqual(again["status"], "blocked")
        self.assertIn("未覆盖", again["message"])
        self.assertEqual(video.read_bytes(), b"candidate video")

    def test_invalid_import_paths_and_links_block_before_approval(self):
        approval = Mock()
        with patch.object(pc, "_run") as process:
            for source in ("../private.png", "https://example.test/a.png", "C:/out.png", "photo.png:alt",
                           "private-key.png", "x\\photo.png", "fake.png"):
                with self.subTest(source=source):
                    d = json.loads(self.brief_file.read_text(encoding="utf-8"))
                    d["players"][0]["highlight"] = source
                    (self.brief_file.parent / "fake.png").write_bytes(b"ffconcat version 1.0")
                    write_json(self.brief_file, d)
                    self.assertEqual(self.call("preflight", brief=self.brief, approve=approval)["status"], "blocked")
            alias = self.brief_file.parent / "alias.png"
            try:
                os.link(self.brief_file.parent / "photo.png", alias)
            except OSError:
                pass
            else:
                d["players"][0]["highlight"] = "alias.png"
                write_json(self.brief_file, d)
                self.assertEqual(self.call("build", brief=self.brief, approve=approval)["status"], "blocked")
        process.assert_not_called()
        approval.assert_not_called()

    def test_denial_and_change_after_approval_never_execute(self):
        result, consent, process = self.create_job(approved=False)
        self.assertEqual(result["status"], "denied")
        self.assertIsInstance(consent.call_args.args[0], Approval)
        self.assertIn("不是", pc.PAPER_CUT_TOOL["function"]["description"])
        process.assert_not_called()

        def mutate(request):
            self.assertEqual(request.action, "paper_cut_preflight")
            self.assertEqual(Path(request.path), self.brief_file)
            self.brief_file.write_bytes(self.brief_file.read_bytes() + b"\n")
            return True

        with patch.object(pc, "_run") as process:
            result = self.call("preflight", brief=self.brief, approve=mutate)
        self.assertEqual(result["status"], "blocked", result)
        process.assert_not_called()
        self.assertFalse((self.root / "outputs").exists())

    def test_preflight_uses_real_import_and_only_reports_preflight(self):
        with patch.object(pc, "_run", side_effect=self.fake_runner) as process:
            result = self.call("preflight", brief=self.brief, approve=Mock(return_value=True))
        self.assertEqual(result["status"], "preflight_ok", result)
        self.assertFalse(result["synthetic"])
        self.assertEqual(result["frames"], 504)
        self.assertEqual([call.args[0] for call in process.call_args_list], ["preflight"])
        self.assertFalse((self.root / "outputs").exists())

    def test_build_and_demo_generate_distinct_reviewable_projects(self):
        demo, consent, process = self.create_job()
        self.assertEqual(demo["status"], "built", demo)
        self.assertTrue(demo["synthetic"])
        self.assertEqual(consent.call_args.args[0].action, "paper_cut_demo")
        self.assertEqual([call.args[0] for call in process.call_args_list], ["demo_input", "build", "geometry"])
        with patch.object(pc, "_run", side_effect=self.fake_runner):
            real = self.call("build", brief=self.brief, approve=Mock(return_value=True))
        self.assertEqual(real["status"], "built", real)
        self.assertFalse(real["synthetic"])
        self.assertNotEqual(demo["job_id"], real["job_id"])
        for result in (demo, real):
            self.assertEqual(self.call("status", job_id=result["job_id"])["status"], "built")
            self.assertNotIn("mp4_path", result)
            self.assertTrue((self.root / result["cover_path"]).is_file())

    def test_render_requires_separate_approval_checks_probe_and_never_overwrites(self):
        demo, _, _ = self.create_job()
        self.assertEqual(demo["status"], "built", demo)
        job_id = demo["job_id"]
        with patch.object(pc, "_run", side_effect=self.fake_runner) as process:
            self.assertEqual(self.call("render", job_id=job_id)["status"], "denied")
            process.assert_not_called()
            approval = Mock(return_value=True)
            rendered = self.call("render", job_id=job_id, approve=approval)
            self.assertEqual(rendered["status"], "rendered", rendered)
            self.assertEqual(approval.call_args.args[0].action, "paper_cut_render")
            self.assertEqual([call.args[0] for call in process.call_args_list], ["check", "render", "ffprobe"])
            self.assertEqual(process.call_args_list[0].args[1][2:], ["check", "."])
            self.assertEqual(self.call("status", job_id=job_id)["mp4_path"], rendered["mp4_path"])
            video = self.root / rendered["mp4_path"]
            self.assertEqual(video.read_bytes(), b"candidate video")
            process.reset_mock()
            self.assertEqual(self.call("render", job_id=job_id, approve=approval)["status"], "rendered")
            video.write_bytes(b"tampered")
            invalid = self.call("render", job_id=job_id, approve=approval)
            self.assertEqual(invalid["status"], "blocked")
            self.assertNotIn("mp4_path", invalid)
            self.assertEqual(video.read_bytes(), b"tampered")
            process.assert_not_called()
            self.assertEqual(approval.call_count, 1)

    def test_render_blocks_changed_project_and_probe_failures(self):
        demo, _, _ = self.create_job()
        self.assertEqual(demo["status"], "built", demo)
        job_id = demo["job_id"]
        project = self.root / demo["project_path"]

        def bad_probe(stage, *args):
            if stage == "ffprobe":
                return b'{"streams":[{"width":1920,"height":1080,"avg_frame_rate":"30/1","nb_read_frames":"503"}],"format":{"format_name":"mp4"}}'
            return self.fake_runner(stage, *args)

        with patch.object(pc, "_run", side_effect=bad_probe):
            result = self.call("render", job_id=job_id, approve=Mock(return_value=True))
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("ffprobe", result["message"])
        self.assertFalse((project / "paper-cut.mp4").exists())
        (project / "index.html").write_text("changed source", encoding="utf-8")
        consent = Mock(return_value=True)
        with patch.object(pc, "_run") as process:
            self.assertEqual(self.call("render", job_id=job_id, approve=consent)["status"], "blocked")
        process.assert_not_called()
        consent.assert_not_called()

    def test_signed_job_rejects_modified_or_different_secret_records(self):
        with patch.object(pc, "_run", side_effect=self.fake_runner):
            built = self.call("demo", approve=Mock(return_value=True), secret="fixture-key")
        self.assertEqual(built["status"], "built", built)
        job_id = built["job_id"]
        self.assertEqual(self.call("status", job_id=job_id, secret="fixture-key")["status"], "built")
        self.assertEqual(self.call("status", job_id=job_id, secret="another-key")["status"], "blocked")
        marker = (self.root / built["project_path"]).parent / "built.json"
        signed = json.loads(marker.read_bytes())
        signed["record"]["synthetic"] = False
        write_json(marker, signed)
        self.assertEqual(self.call("status", job_id=job_id, secret="fixture-key")["status"], "blocked")

    def test_env_drops_credentials_and_node_overrides(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "secret-key", "NODE_OPTIONS": "--require=bad",
                                     "NODE_PATH": "bad", "PYTHONPATH": "bad", "PATH": "unsafe-original"}):
            env = pc._env(self.resources, self.root, render=True)
        self.assertFalse({"DEEPSEEK_API_KEY", "NODE_OPTIONS", "NODE_PATH", "PYTHONPATH"} & env.keys())
        self.assertNotIn("unsafe-original", env["PATH"])
        self.assertEqual(env["HYPERFRAMES_BROWSER_PATH"], str(self.resources["browser"]))
        self.assertEqual(env["HYPERFRAMES_NO_AUTO_INSTALL"], "1")

    def test_pinned_package_requires_version_name_and_bin_contract(self):
        package = self.root / "hyperframes"
        (package / "bin").mkdir(parents=True)
        entry = package / "bin/hyperframes.mjs"
        entry.write_text("// fixture", encoding="utf-8")
        manifest = {"version": "0.8.194", "name": "hyperframes", "bin": {"hyperframes": "./bin/hyperframes.mjs"}}
        write_json(package / "package.json", manifest)
        self.assertEqual(pc._pinned_cli(package), entry)
        for changed in ({"version": "0.8.193"}, {"name": "wrong"}, {"bin": {"hyperframes": "../../outside.mjs"}}):
            write_json(package / "package.json", {**manifest, **changed})
            self.assertIsNone(pc._pinned_cli(package))

    def test_runner_regular_log_time_and_sanitization(self):
        def exit_process(argv, **kwargs):
            self.assertFalse(kwargs["shell"])
            stream = kwargs["stdout"]
            self.assertTrue(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
            stream.write(bytes_out)
            stream.flush()
            return process

        process = Mock(returncode=1)
        process.poll.return_value = 1
        bytes_out = b"\x1b[31mBearer secret-1234567890\n"
        with patch.object(pc.subprocess, "Popen", side_effect=exit_process):
            with self.assertRaises(pc._Blocked) as error:
                pc._run("preflight", [sys.executable], self.root, {}, self.root, "secret-1234567890")
            self.assertNotIn("secret-1234567890", str(error.exception))
            self.assertNotIn("\x1b", str(error.exception))
            bytes_out = b"x" * (pc.MAX_LOG + 1)
            with self.assertRaisesRegex(pc._Blocked, "日志超出"):
                pc._run("preflight", [sys.executable], self.root, {}, self.root, "")
            bytes_out = b""
            process.poll.return_value = None
            with patch.dict(pc.LIMITS, {"preflight": 0}), patch.object(pc, "_stop") as stop:
                with self.assertRaisesRegex(pc._Blocked, "时间上限"):
                    pc._run("preflight", [sys.executable], self.root, {}, self.root, "")
                stop.assert_called_once_with(process)


if __name__ == "__main__":
    unittest.main()
