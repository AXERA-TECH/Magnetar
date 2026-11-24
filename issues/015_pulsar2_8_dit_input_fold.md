# Pulsar2 8.0 深层 DiT 输入消失：U8 activation 动态范围

关联上游报告：<https://github.com/AXERA-TECH/Magnetar/issues/1>

## 现象

Pulsar2 8.0（commit `e9a1aa15`）编译 GPT-SoVITS v5turbo CFM 的 11-block
DiT step graph 后，AX650 板端输出几乎与主输入 `x` 无关：

| 模型 | ONNX real-vs-zero-x | AXMODEL real-vs-zero-x | AXMODEL vs ONNX |
|------|---------------------|------------------------|-----------------|
| 8 blocks（对照） | 0.473 | 0.481 | 0.641 |
| 11 blocks | 0.466 | 0.99996 | 0.149 |

同一块 AX650（`10.126.35.116`，AX650C，8 GB CMM）复测得到
`AXMODEL vs ONNX=0.148513`、`real-vs-zero=0.999960`，与上游报告一致。

## 根因

不是 ONNX 导出丢输入，也不是简单的 DCE/输入分支折叠。Pulsar2 量化日志明确列出
残差链和 LayerNorm 节点存在 `big than 10^6` 的 activation range。默认 U8
activation 下，这些段的量化/校准塌缩后，`x` 对输出的影响被压掉，最后表现为
输出近似常量。

以下尝试都不能恢复输入依赖：

- 仅 `disable_onnx_optimization=true`；
- 仅 `quant.disable_quant_optimization=true`；
- 两者同时关闭（还需补 LayerNorm bias，仍折叠）；
- `NPU1` 改 `NPU2`；
- 8-block + 3-block ONNX 子图切分；
- 把首个 `Concat(x, cond, ...) → MatMul` 拆成三个 MatMul；
- 全 FP32 activation（AX650 不支持 depthwise float Conv 和 float LayerNorm）。

只把日志列出的部分大范围节点升 U16 后恢复输入依赖，但精度不足：

```text
cosine vs ONNX = 0.965094
real-vs-zero  = 0.438507  (ONNX 0.465952)
```

将全部 activation 算子升 U16、权重保持 S8 后通过精度门槛。

## 已验证规避方案

```bash
PULSAR2_QUANT_ALL_U16=true
```

Magnetar 会写入：

```json
{
  "quant": {
    "layer_configs": [{
      "op_types": [
        "Add", "Concat", "Conv", "Cos", "Div", "Erf", "Gemm", "Greater",
        "LayerNormalization", "MatMul", "Mul", "Neg", "Pow", "ReduceL2",
        "ReduceMean", "Reshape", "Sigmoid", "Sin", "Slice", "Softmax",
        "Softplus", "Split", "Squeeze", "Tanh", "Transpose", "Unsqueeze",
        "Where"
      ],
      "data_type": "U16",
      "weight_data_type": "S8",
      "output_data_type": "U16"
    }]
  }
}
```

启用该项时，Magnetar 还会自动给省略可选 B 输入的 `LayerNormalization`
补全零 bias，绕过 Pulsar2 `Transformer_LNFC_step1` 的 `KeyError('bias')`；
该修改数学等价。

也可直接传入：

```python
compile.run(
    task_dir,
    target_hw="AX650",
    pulsar_image=pulsar_image,
    quant_all_u16=True,
)
```

4 个真实校准/验证样本的 AX650 板测：

| case | AXMODEL vs ONNX | AXMODEL real-vs-zero | ONNX real-vs-zero |
|------|------------------|----------------------|-------------------|
| 0 | 0.998052 | 0.461702 | 0.465952 |
| 1 | 0.996887 | 0.494950 | 0.501231 |
| 2 | 0.995233 | 0.522237 | 0.528280 |
| 3 | 0.990757 | 0.571617 | 0.587507 |

- cosine mean `0.995232`，min `0.990757`，通过 ≥0.99；
- AXMODEL 输出 std `2.2946`，ONNX `2.2721`；
- axmodel `193,077,594` B，原始报告模型 `186,377,033` B，增加约 3.6%；
- 编译统计 MACs `118,045,114,368`（U16 实现开销，不代表 Wall-clock）。

这是一项面向大动态范围 DiT 的可选 U16 activation 配置，默认仍保持 INT8/U8。

## 检测

仅比较 ONNX/AXMODEL 的单样本 cosine 容易把“输入失效”误判为普通精度差。
Magnetar SIMULATE 默认对主输入额外执行一次 real-vs-zero 对分：

- 只有 ONNX 对置零明显敏感、AXMODEL 几乎不变时，才判定 `folded=true`；
- 默认容忍 1% 相对敏感性，避免把正常量化衰减误报为分支丢失；
- `MAGNETAR_INPUT_SENSITIVITY_NAMES=all` 可检查全部输入；
- 命中后 metrics/report 保留 `input_sensitivity`，并以 `validation_mismatch` 阻断。

复现仓库：<https://github.com/yuyun2000/pulsar2-dit-input-fold-repro>。
