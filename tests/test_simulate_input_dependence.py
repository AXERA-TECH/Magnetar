"""SIMULATE 多输入与输入分支折叠检测测试（不访问真实板子）。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from magnetar.io_format import write_ax_run_model_inputs  # noqa: E402
from magnetar.stages import simulate  # noqa: E402


def _model_meta():
    return {
        "inputs": [
            {"name": "x", "shape": [1, 3], "dtype": "float32"},
            {"name": "cond", "shape": [1, 3], "dtype": "float32"},
        ],
        "outputs": [{"name": "v_pred", "shape": [1, 3], "dtype": "float32"}],
    }


class SimulateInputDependenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="magnetar_sim_dep_"))
        (self.tmp / "export").mkdir()
        (self.tmp / "export" / "model_meta.json").write_text(
            json.dumps(_model_meta()), encoding="utf-8"
        )
        (self.tmp / "compile").mkdir()
        (self.tmp / "compile" / "model.axmodel").write_bytes(b"model")
        self.sample = {
            "x": np.array([[1.0, 2.0, 3.0]], dtype=np.float32),
            "cond": np.array([[4.0, 5.0, 6.0]], dtype=np.float32),
        }

    def test_normalize_multi_input_dict(self):
        feeds = simulate._normalize_inputs(self.sample, _model_meta())
        self.assertEqual(list(feeds), ["x", "cond"])
        with self.assertRaisesRegex(ValueError, "输入张量名不匹配"):
            simulate._normalize_inputs({"x": self.sample["x"]}, _model_meta())

    def test_ax_run_model_writes_all_inputs_in_meta_order(self):
        out = self.tmp / "board_input"
        write_ax_run_model_inputs(out, self.sample)
        self.assertEqual(
            (out / "input_list.txt").read_text(encoding="utf-8").splitlines(),
            ["x.bin", "cond.bin"],
        )
        self.assertTrue((out / "x.bin").is_file())
        self.assertTrue((out / "cond.bin").is_file())

    def test_folded_input_is_detected_even_when_main_cosine_masks_it(self):
        def fake_onnx(_task_dir, feeds_by_key, _output_index):
            return {
                key: self._fake_output(feeds)
                for key, feeds in feeds_by_key.items()
            }

        def fake_ax(_task_dir, feeds_by_key, *_args):
            real = feeds_by_key["baseline"]
            real = self._fake_output(real)
            return {key: real.copy() for key in feeds_by_key}

        with mock.patch.object(simulate, "_onnx_references", side_effect=fake_onnx), \
                mock.patch.object(simulate, "_run_pulsar2", side_effect=fake_ax):
            with self.assertRaisesRegex(
                RuntimeError,
                r"\[validation_mismatch\].*折叠输入分支.*PULSAR2_QUANT_ALL_U16",
            ):
                simulate.run(
                    self.tmp, self.sample, "pkg:/unused", sensitivity_inputs=["x"]
                )

        metrics = json.loads(
            (self.tmp / "simulate" / "metrics.json").read_text(encoding="utf-8")
        )
        self.assertAlmostEqual(metrics["cosine_similarity"], 1.0, places=6)
        self.assertTrue(metrics["input_sensitivity"]["x"]["folded"])
        self.assertGreater(
            metrics["input_sensitivity"]["x"]["onnx_real_vs_zero_cosine"], 0.9
        )

    @staticmethod
    def _fake_output(feeds):
        return np.array(
            [[1.0 + float(feeds["x"][0, 0]), 2.0, 3.0]],
            dtype=np.float32,
        )

    def test_ax_following_onnx_zero_input_passes(self):
        def fake_onnx(_task_dir, feeds_by_key, _output_index):
            return {
                key: self._fake_output(feeds)
                for key, feeds in feeds_by_key.items()
            }

        def fake_ax(_task_dir, feeds_by_key, *_args):
            return {
                key: self._fake_output(feed)
                for key, feed in feeds_by_key.items()
            }

        with mock.patch.object(simulate, "_onnx_references", side_effect=fake_onnx), \
                mock.patch.object(simulate, "_run_pulsar2", side_effect=fake_ax):
            metrics = simulate.run(
                self.tmp, self.sample, "pkg:/unused", sensitivity_inputs=["x"]
            )

        sensitivity = metrics["input_sensitivity"]["x"]
        self.assertFalse(sensitivity["folded"])
        self.assertAlmostEqual(
            sensitivity["axmodel_real_vs_zero_cosine"],
            sensitivity["onnx_real_vs_zero_cosine"],
            places=6,
        )
        self.assertTrue(
            (self.tmp / ".magnetar-state.json").is_file()
        )


if __name__ == "__main__":
    unittest.main()
