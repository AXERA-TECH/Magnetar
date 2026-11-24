"""COMPILE 对 AX8860 的配置生成测试（不启动 Pulsar2 编译）。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from magnetar.pulsar2_util import extract_pulsar2_proto  # noqa: E402
from magnetar.stages.compile import _build_config, _config_bool, run  # noqa: E402


class CompileHardwareTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="magnetar_compile_hw_"))
        self.home = self.tmp / "pulsar2-8.0"
        (self.home / "bin").mkdir(parents=True)
        (self.home / "bin" / "pulsar2").touch()
        cfg = self.home / "pulsar2" / "axnn" / "yamain" / "config"
        cfg.mkdir(parents=True)
        (cfg / "common.proto").write_text(
            "enum DataType {\n  U8 = 1;\n  FP32 = 10;\n}\n"
            "enum HardwareType {\n  AX650 = 0;\n  AX620E = 1;\n  AX8860 = 2;\n}\n"
            "enum NPUMode {\n  NPU1 = 0;\n  NPU2 = 1;\n  NPU3 = 2;\n  NPU4 = 3;\n}\n",
            encoding="utf-8",
        )
        (cfg / "build_config.proto").write_text(
            "enum ModelType {\n  ONNX = 0;\n}\n", encoding="utf-8"
        )
        extract_pulsar2_proto(f"pkg:{self.home}", force=True)

        self.task = self.tmp / "task"
        (self.task / "export").mkdir(parents=True)
        (self.task / "export" / "model_meta.json").write_text(
            json.dumps({
                "inputs": [{
                    "name": "input",
                    "shape": [1, 3, 224, 224],
                    "layout": "NCHW",
                    "dtype": "float32",
                }]
            }),
            encoding="utf-8",
        )

    def test_ax8860_uses_four_npu_cores(self):
        cfg = _build_config(
            self.task,
            "ax8860",
            f"pkg:{self.home}",
            npu_mode="npu4",
        )
        self.assertEqual(cfg["target_hardware"], "AX8860")
        self.assertEqual(cfg["npu_mode"], "NPU4")
        self.assertEqual(cfg["input_shapes"], "input:1x3x224x224")
        self.assertTrue(cfg["onnx_opt"]["enable_onnxsim"])
        self.assertNotIn("layer_configs", cfg["quant"])

    def test_ax8860_rejects_unsupported_npu_mode(self):
        with self.assertRaisesRegex(ValueError, "AX8860 仅支持"):
            _build_config(
                self.task,
                "AX8860",
                f"pkg:{self.home}",
                npu_mode="NPU3",
            )

    def test_ax8860_requires_pulsar2_8(self):
        from magnetar.errors import MagnetarError
        old_home = self.tmp / "7.0-patch1"
        (old_home / "bin").mkdir(parents=True)
        (old_home / "bin" / "pulsar2").touch()
        with self.assertRaises(MagnetarError) as ctx:
            run(
                self.task,
                "AX8860",
                f"pkg:{old_home}",
                skip_validation=True,
            )
        self.assertEqual(ctx.exception.code, "blocked_pulsar2")

    def test_quant_all_u16_workaround_is_configurable(self):
        cfg = _build_config(
            self.task,
            "AX650",
            f"pkg:{self.home}",
            quant_all_u16=True,
        )
        layer = cfg["quant"]["layer_configs"][0]
        self.assertEqual(layer["data_type"], "U16")
        self.assertEqual(layer["weight_data_type"], "S8")
        self.assertEqual(layer["output_data_type"], "U16")
        self.assertIn("MatMul", layer["op_types"])
        self.assertIn("LayerNormalization", layer["op_types"])
        self.assertFalse(cfg["quant"]["highest_mix_precision"])
        self.assertEqual(cfg["onnx_opt"]["disable_onnx_optimization"], False)

    def test_config_bool_parser(self):
        for value in (True, "true", "1", "yes", "on"):
            self.assertTrue(_config_bool(value))
        for value in (False, "false", "0", "no", "", None):
            self.assertFalse(_config_bool(value))

    def test_run_reads_quant_all_u16_from_environment(self):
        def fake_run_pulsar2(*_args, **_kwargs):
            (self.task / "compile").mkdir(exist_ok=True)
            (self.task / "compile" / "model.axmodel").write_bytes(b"model")
            return ""

        with mock.patch.dict(
            os.environ, {"PULSAR2_QUANT_ALL_U16": "true"}
        ), mock.patch(
            "magnetar.pulsar2_util.run_pulsar2", side_effect=fake_run_pulsar2
        ), mock.patch(
            "magnetar.onnx_graph.add_missing_layernorm_bias", return_value=0
        ):
            run(
                self.task,
                "AX650",
                f"pkg:{self.home}",
                skip_validation=True,
            )
        cfg = json.loads(
            (self.task / "compile" / "pulsar2_config.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            cfg["quant"]["layer_configs"][0]["data_type"], "U16"
        )


if __name__ == "__main__":
    unittest.main()
