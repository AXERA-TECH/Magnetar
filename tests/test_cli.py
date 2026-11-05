"""CLI（交互式 init + Preflight + Agent 启动器）测试。"""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from magnetar import cli  # noqa: E402


def _fake_pulsar2(root: Path) -> Path:
    home = root / "pulsar2" / "9.9"
    (home / "bin").mkdir(parents=True, exist_ok=True)
    p = home / "bin" / "pulsar2"
    p.write_text("#!/bin/bash\necho stub\n")
    p.chmod(0o755)
    return home


class CliTest(unittest.TestCase):
    def test_parse_keyvals(self):
        self.assertEqual(
            cli.parse_keyvals(["SOURCE=/tmp/a.onnx", "--yes",
                               "TARGET_HARDWARE=AX650", "--force"]),
            {"SOURCE": "/tmp/a.onnx", "TARGET_HARDWARE": "AX650"},
        )

    def test_write_rc_keeps_template_and_extra(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cfg = {"SOURCE": "/tmp/a.onnx", "TARGET_HARDWARE": "AX650",
                   "CALIBRATION_DIR": "/data/calib", "EXPORT_SCRIPT": "/tmp/build.py"}
            rc = cli._write_rc(root, cfg)
            text = rc.read_text(encoding="utf-8")
            self.assertIn("SOURCE=/tmp/a.onnx", text)
            self.assertIn("TARGET_HARDWARE=AX650", text)
            self.assertIn("CALIBRATION_DIR=/data/calib", text)
            self.assertIn("EXPORT_SCRIPT=/tmp/build.py", text)
            self.assertIn("PULSAR2", text)

    def test_interactive_init_answers(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            answers = ["", "/tmp/m.onnx", "", "python", "", "", "", "n", "y"]
            fake_stdin = mock.MagicMock()
            fake_stdin.isatty.return_value = True
            with mock.patch("magnetar.cli.sys.stdin", fake_stdin), \
                    mock.patch("magnetar.cli.input", side_effect=answers):
                rc = cli.cmd_init([], root)
            self.assertEqual(rc, 0)
            text = (root / ".magnetarrc").read_text(encoding="utf-8")
            self.assertIn("SOURCE=/tmp/m.onnx", text)
            self.assertIn("TARGET_HARDWARE=AX650", text)
            self.assertIn("SDK_LANG=python", text)
            self.assertIn("AUTO_APPROVE=false", text)

    def test_interactive_init_ax8860_npu4(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            answers = [
                "", "/tmp/m.onnx", "AX8860", "NPU4", "python",
                "", "", "", "n", "y",
            ]
            fake_stdin = mock.MagicMock()
            fake_stdin.isatty.return_value = True
            with mock.patch("magnetar.cli.sys.stdin", fake_stdin), \
                    mock.patch("magnetar.cli.input", side_effect=answers):
                rc = cli.cmd_init([], root)
            self.assertEqual(rc, 0)
            text = (root / ".magnetarrc").read_text(encoding="utf-8")
            self.assertIn("TARGET_HARDWARE=AX8860", text)
            self.assertIn("NPU_MODE=NPU4", text)

    def test_dry_run_prints_agent_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / "model.onnx"
            src.write_bytes(b"fake")
            home = _fake_pulsar2(root)
            out = io.StringIO()
            with mock.patch("sys.stdout", out), \
                    mock.patch.dict(os.environ, {"PULSAR2_HOME": str(home)}):
                rc = cli.cmd_run(
                    ["--dry-run", "SOURCE=" + str(src),
                     "TARGET_HARDWARE=AX650", "SDK_LANG=python"], root)
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("Magnetar Agent", text)
            self.assertIn("SOURCE=" + str(src), text)
            self.assertIn("不启动 Agent", text)

    def test_run_launches_configured_agent(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / "model.onnx"
            src.write_bytes(b"fake")
            home = _fake_pulsar2(root)
            calls = []
            with mock.patch.dict(os.environ, {"PULSAR2_HOME": str(home)}), \
                    mock.patch("magnetar.cli.shutil.which",
                               return_value="/fake/codex"), \
                    mock.patch("magnetar.cli.subprocess.run") as run:
                run.return_value.returncode = 0
                rc = cli.cmd_run(
                    ["--agent", "codex", "SOURCE=" + str(src),
                     "TARGET_HARDWARE=AX650", "SDK_LANG=python"], root)
                calls = run.call_args.args[0]
                cwd = run.call_args.kwargs.get("cwd")
            self.assertEqual(rc, 0)
            self.assertEqual(calls[0], "codex")
            self.assertEqual(calls[1], "exec")
            self.assertIn("Magnetar Agent", calls[-1])
            self.assertEqual(cwd, str(REPO_ROOT))

    def test_dry_run_blocks_missing_source(self):
        with tempfile.TemporaryDirectory() as d:
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                rc = cli.cmd_run(
                    ["--dry-run", "SOURCE=/no/such/model.onnx"], Path(d))
            self.assertEqual(rc, 1)
            self.assertIn("Preflight 未通过", out.getvalue())

    def test_init_recipe_prefills_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            rc = cli.cmd_init(["--recipe", "yolov8n", "--yes"], root)
            self.assertEqual(rc, 0)
            text = (root / ".magnetarrc").read_text(encoding="utf-8")
            self.assertIn("RECIPE=yolov8n", text)
            self.assertIn("ALLOW_EXPLORE=true", text)
            self.assertIn("MODEL_NAME=yolov8n", text)
            self.assertIn("SOURCE=https://github.com/ultralytics", text)

    def test_list_recipes(self):
        with tempfile.TemporaryDirectory() as d:
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                rc = cli.cmd_list_recipes([], Path(d))
            self.assertEqual(rc, 0)
            self.assertIn("yolov8n", out.getvalue())
            self.assertIn("mobilenet_v2", out.getvalue())


if __name__ == "__main__":
    unittest.main()
