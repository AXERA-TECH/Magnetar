"""Preflight 的 Pulsar2 8.0 / AX8860 硬件校验测试。"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from magnetar.preflight import SUPPORTED_HARDWARE, run_preflight  # noqa: E402


class PreflightHardwareTest(unittest.TestCase):
    def test_ax8860_npu_modes(self):
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "model.onnx"
            model.write_bytes(b"fake")
            home = Path(d) / "pulsar2" / "8.0"
            (home / "bin").mkdir(parents=True)
            (home / "bin" / "pulsar2").touch()
            cfg = {
                "SOURCE": str(model),
                "TARGET_HARDWARE": "AX8860",
                "NPU_MODE": "NPU4",
                "PULSAR2_HOME": str(home),
            }
            with mock.patch(
                "magnetar.preflight.find_pulsar2_home",
                return_value=home,
            ):
                result = run_preflight(cfg, REPO_ROOT)
        self.assertIn("AX8860", SUPPORTED_HARDWARE)
        self.assertTrue(result["ok"])
        self.assertFalse(any("不在内置清单" in w for w in result["warnings"]))

    def test_ax8860_rejects_npu3(self):
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "model.onnx"
            model.write_bytes(b"fake")
            home = Path(d) / "pulsar2" / "8.0"
            (home / "bin").mkdir(parents=True)
            (home / "bin" / "pulsar2").touch()
            cfg = {
                "SOURCE": str(model),
                "TARGET_HARDWARE": "AX8860",
                "NPU_MODE": "NPU3",
                "PULSAR2_HOME": str(home),
            }
            with mock.patch(
                "magnetar.preflight.find_pulsar2_home",
                return_value=home,
            ):
                result = run_preflight(cfg, REPO_ROOT)
        self.assertFalse(result["ok"])
        self.assertTrue(any("NPU_MODE=NPU3" in e for e in result["errors"]))


if __name__ == "__main__":
    unittest.main()
