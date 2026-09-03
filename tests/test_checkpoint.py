"""产物级 Checkpoint 与失败固化测试。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from magnetar.checkpoint import (  # noqa: E402
    is_up_to_date,
    record_failure,
    resume_brief,
)
from magnetar.stages.state import load as load_state  # noqa: E402
from magnetar.stages.state import mark_stage  # noqa: E402


def _make_task(root: Path) -> Path:
    td = root / "task"
    for rel in ("export", "export/calib_data", "compile", "simulate", "origin"):
        (td / rel).mkdir(parents=True, exist_ok=True)
    (td / "config.json").write_text(json.dumps({
        "SOURCE": "/tmp/model.onnx", "TARGET_HARDWARE": "AX650",
        "MODEL_NAME": "demo", "SDK_LANG": "python",
    }), encoding="utf-8")
    return td


class CheckpointTest(unittest.TestCase):
    def test_mark_stage_records_and_invalidates_on_config_change(self):
        with tempfile.TemporaryDirectory() as d:
            td = _make_task(Path(d))
            (td / "export" / "model.onnx").write_bytes(b"onnx")
            (td / "export" / "model_meta.json").write_text("{}", encoding="utf-8")
            (td / "export" / "export_report.md").write_text("report", encoding="utf-8")
            (td / "export" / "calib_data" / "x.tar.gz").write_bytes(b"calib")
            mark_stage(td, "EXPORT")
            self.assertTrue(is_up_to_date(td, "EXPORT"))

            cfg = json.loads((td / "config.json").read_text(encoding="utf-8"))
            cfg["SOURCE"] = "/tmp/other.onnx"
            (td / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            self.assertFalse(is_up_to_date(td, "EXPORT"))

    def test_output_change_invalidates_stage(self):
        with tempfile.TemporaryDirectory() as d:
            td = _make_task(Path(d))
            ax = td / "compile" / "model.axmodel"
            ax.write_bytes(b"ax-v1")
            (td / "compile" / "compile_report.md").write_text("ok", encoding="utf-8")
            mark_stage(td, "COMPILE")
            self.assertTrue(is_up_to_date(td, "COMPILE"))

            ax.write_bytes(b"ax-v2-longer")
            self.assertFalse(is_up_to_date(td, "COMPILE"))

    def test_failure_record_and_brief(self):
        with tempfile.TemporaryDirectory() as d:
            td = _make_task(Path(d))
            rec = record_failure(
                td, "COMPILE", code="compile_failed",
                message="算子不支持", hints=["改用 U16 重试"],
                log_files=["compile/compile.log"])
            self.assertEqual(rec["attempts"], 1)
            self.assertTrue((td / ".magnetar-failures" / "COMPILE.json").is_file())
            state = load_state(td)
            self.assertEqual(state["status"], "blocked")
            self.assertEqual(state["attempts"]["COMPILE"], 1)

            brief = resume_brief(td)
            self.assertIn("compile_failed", brief["text"])
            self.assertIn("改用 U16 重试", brief["text"])

            record_failure(td, "COMPILE", code="compile_failed",
                           message="再次失败")
            self.assertEqual(load_state(td)["attempts"]["COMPILE"], 2)

            # 阶段成功后清除同阶段失败现场
            mark_stage(td, "COMPILE")
            self.assertNotIn("last_failure", load_state(td))

    def test_skipped_stage_has_no_fingerprint(self):
        with tempfile.TemporaryDirectory() as d:
            td = _make_task(Path(d))
            mark_stage(td, "RUNONBOARD", status="skipped",
                       summary="BOARD 未配置")
            self.assertNotIn("RUNONBOARD",
                             load_state(td).get("stage_fingerprints", {}))

    def test_blocked_mark_auto_records_failure(self):
        with tempfile.TemporaryDirectory() as d:
            td = _make_task(Path(d))
            mark_stage(td, "EXPORT", status="blocked",
                       summary="动态 shape 静态化失败")
            self.assertTrue(
                (td / ".magnetar-failures" / "EXPORT.json").is_file())
            state = load_state(td)
            self.assertEqual(state["attempts"]["EXPORT"], 1)
            self.assertIn("EXPORT", resume_brief(td)["last_failure"]["stage"])


if __name__ == "__main__":
    unittest.main()
