"""Small, math-preserving ONNX graph repairs for Pulsar2 compilation."""
from pathlib import Path


def add_missing_layernorm_bias(onnx_path: Path | str) -> int:
    """Add zero bias inputs to LayerNormalization nodes that omitted optional B.

    Pulsar2 8.0's Transformer_LNFC transform assumes the third input exists.
    The added bias is all zero, so graph outputs are unchanged.
    """
    import numpy as np
    import onnx
    from onnx import helper

    path = Path(onnx_path)
    model = onnx.load(path, load_external_data=False)
    initializers = {tensor.name: tensor for tensor in model.graph.initializer}
    added = 0
    for index, node in enumerate(model.graph.node):
        if node.op_type != "LayerNormalization":
            continue
        if len(node.input) >= 3 and node.input[2]:
            continue
        if len(node.input) < 2:
            raise ValueError(f"{node.name}: LayerNormalization 缺少 scale 输入")
        scale = initializers.get(node.input[1])
        if scale is None:
            raise ValueError(
                f"{node.name}: LayerNormalization scale {node.input[1]!r} 不是常量"
            )
        dims = list(scale.dims)
        bias_name = f"magnetar_ln_zero_bias_{index}"
        bias = helper.make_tensor(
            bias_name,
            onnx.TensorProto.FLOAT,
            dims,
            np.zeros(dims, dtype=np.float32).tobytes(),
            raw=True,
        )
        model.graph.initializer.append(bias)
        initializers[bias_name] = bias
        if len(node.input) == 2:
            node.input.append(bias_name)
        else:
            node.input[2] = bias_name
        added += 1
    if added:
        onnx.save_model(model, path)
    return added
