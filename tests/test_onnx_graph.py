"""ONNX graph repair tests."""
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from magnetar.onnx_graph import add_missing_layernorm_bias  # noqa: E402


class OnnxGraphRepairTest(unittest.TestCase):
    def test_adds_zero_bias_to_layernorm_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.onnx"
            scale = numpy_helper.from_array(
                np.ones((4,), dtype=np.float32), name="scale"
            )
            graph = helper.make_graph(
                [
                    helper.make_node(
                        "LayerNormalization",
                        ["x", "scale"],
                        ["y"],
                        name="ln",
                        axis=-1,
                    )
                ],
                "ln_graph",
                [helper.make_tensor_value_info(
                    "x", TensorProto.FLOAT, [1, 4]
                )],
                [helper.make_tensor_value_info(
                    "y", TensorProto.FLOAT, [1, 4]
                )],
                [scale],
            )
            model = helper.make_model(
                graph, opset_imports=[helper.make_opsetid("", 18)]
            )
            onnx.save_model(model, path)

            self.assertEqual(add_missing_layernorm_bias(path), 1)
            repaired = onnx.load(path)
            node = next(node for node in repaired.graph.node
                        if node.op_type == "LayerNormalization")
            self.assertEqual(len(node.input), 3)
            bias = next(
                tensor for tensor in repaired.graph.initializer
                if tensor.name == node.input[2]
            )
            self.assertEqual(
                list(numpy_helper.to_array(bias)),
                [0.0, 0.0, 0.0, 0.0],
            )
            self.assertEqual(add_missing_layernorm_bias(path), 0)


if __name__ == "__main__":
    unittest.main()
