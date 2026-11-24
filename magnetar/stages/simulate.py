"""SIMULATE: ONNX vs AXMODEL 精度与输入依赖对分。

有板必上板：优先板端 ax_run_model（秒级），找不到板或板端失败时才回退
pulsar2 run（分钟级）。

除主输入真实样本的对分外，还会把一个主输入置零，比较 ONNX 与 AXMODEL
对同一扰动的响应。Pulsar2 8.0 曾在深层 DiT 图上把主输入分支静默折叠：
单样本 cosine 可能只表现为精度差，单看 real-vs-zero 才会暴露输入已失效。
"""
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

import numpy as np


def cosine(a, b):
    a, b = a.astype(np.float32).reshape(-1), b.astype(np.float32).reshape(-1)
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-12))


def _load_model_meta(task_dir: Path) -> dict:
    path = task_dir / "export" / "model_meta.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def _normalize_inputs(sample, model_meta: dict) -> dict[str, np.ndarray]:
    """把 ndarray / 序列 / dict 样本统一成按 model_meta 命名的多输入 dict。"""
    inputs_meta = model_meta.get("inputs") or []
    names = [str(item["name"]) for item in inputs_meta]
    if isinstance(sample, Mapping):
        feeds = {
            str(name): np.ascontiguousarray(array, dtype=np.float32)
            for name, array in sample.items()
        }
        missing = [name for name in names if name not in feeds]
        extra = [name for name in feeds if names and name not in names]
        if missing or extra:
            raise ValueError(
                f"输入张量名不匹配：缺失 {missing}，多余 {extra}；"
                f"model_meta.inputs={names}"
            )
    elif names:
        if isinstance(sample, list | tuple):
            arrays = list(sample)
        else:
            arrays = [sample]
        if len(arrays) != len(names):
            raise ValueError(
                f"模型需要 {len(names)} 个输入 {names}，当前只提供 {len(arrays)} 个；"
                "多输入模型请传 {tensor_name: ndarray}"
            )
        feeds = {
            name: np.ascontiguousarray(array, dtype=np.float32)
            for name, array in zip(names, arrays)
        }
    else:
        if isinstance(sample, list | tuple):
            if len(sample) != 1:
                raise ValueError("缺少 model_meta，无法确定多输入顺序")
            sample = sample[0]
        feeds = {"input": np.ascontiguousarray(sample, dtype=np.float32)}

    for item in inputs_meta:
        name = str(item["name"])
        expected = tuple(int(dim) for dim in item.get("shape") or ())
        actual = tuple(feeds[name].shape)
        if expected and len(expected) == len(actual):
            bad = [
                (index, expected_dim, actual_dim)
                for index, (expected_dim, actual_dim) in enumerate(zip(expected, actual))
                if expected_dim >= 0 and expected_dim != actual_dim
            ]
            if bad:
                raise ValueError(
                    f"输入 {name} shape 不符：实际 {actual}，model_meta 期望 {expected}"
                )
    return feeds


def _resolve_io(raw_io: str | None, values: list[dict], kind: str) -> dict:
    if not values:
        if kind == "output":
            return {"name": "logits", "shape": []}
        raise ValueError("model_meta 缺少 inputs，无法执行 SIMULATE")
    if raw_io is None:
        return values[0]
    for value in values:
        if value.get("name") == raw_io:
            return value
    raise ValueError(
        f"{kind} '{raw_io}' 不在 model_meta.{kind}s 中："
        f"{[value.get('name') for value in values]}"
    )


def _selected_sensitivity_inputs(
    primary: str, available: list[str], requested: Sequence[str] | None
) -> list[str]:
    raw = requested
    if raw is None:
        env = os.environ.get("MAGNETAR_INPUT_SENSITIVITY_NAMES", "").strip()
        if env:
            raw = [name.strip() for name in env.split(",") if name.strip()]
    if raw is None:
        return [primary]
    result = list(dict.fromkeys(str(name) for name in raw))
    if result == ["all"]:
        return available
    unknown = [name for name in result if name not in available]
    if unknown:
        raise ValueError(
            f"MAGNETAR_INPUT_SENSITIVITY_NAMES 含未知输入 {unknown}；可选 {available}"
        )
    return result or [primary]


def _onnx_references(
    task_dir: Path,
    feeds_by_key: Mapping[str, Mapping[str, np.ndarray]],
    output_index: int,
) -> dict[str, np.ndarray]:
    import onnxruntime as ort

    sess = ort.InferenceSession(
        str(task_dir / "export" / "model.onnx"),
        providers=["CPUExecutionProvider"],
    )
    result = {}
    for key, feeds in feeds_by_key.items():
        outputs = sess.run(None, dict(feeds))
        if output_index >= len(outputs):
            raise ValueError(
                f"ONNX 只有 {len(outputs)} 个输出，无法读取第 {output_index} 个"
            )
        result[key] = outputs[output_index].astype(np.float32)
    return result


def _input_sensitivity(onnx_real, onnx_zero, ax_real, ax_zero) -> dict:
    onnx_cos = cosine(onnx_real, onnx_zero)
    ax_cos = cosine(ax_real, ax_zero)
    onnx_delta = 1.0 - onnx_cos
    ax_delta = 1.0 - ax_cos
    # ONNX 对该输入明显敏感，而 AXMODEL 几乎完全不变，才判定为分支折叠。
    # 1% 相对容忍度避免把量化造成的敏感性衰减误判成整个输入丢失。
    folded = onnx_delta >= 1e-3 and ax_delta <= max(1e-5, onnx_delta * 0.01)
    return {
        "onnx_real_vs_zero_cosine": onnx_cos,
        "axmodel_real_vs_zero_cosine": ax_cos,
        "onnx_sensitivity": onnx_delta,
        "axmodel_sensitivity": ax_delta,
        "folded": bool(folded),
    }


def run(task_dir: Path, sample, pulsar_image: str,
        input_name: str | None = None, output_name: str | None = None,
        board: dict | None = None,
        target_hw: str | None = None, board_pwd: str = "123456",
        sensitivity_inputs: Sequence[str] | None = None) -> dict:
    """SIMULATE 主入口：有板优先板端快速通道，无板才回退 Pulsar2 仿真。

    ``sample`` 支持单 ndarray、按 model_meta 顺序的序列，或多输入 dict。
    默认检查主输入的 real-vs-zero 响应；可用 ``MAGNETAR_INPUT_SENSITIVITY_NAMES``
    指定逗号分隔的输入名，或设为 ``all`` 检查全部输入。
    """
    from magnetar.errors import MagnetarError
    from magnetar.stages.events import log_error
    from magnetar.stages.state import mark_stage

    sd = task_dir / "simulate"
    sd.mkdir(parents=True, exist_ok=True)

    model_meta = _load_model_meta(task_dir)
    feeds = _normalize_inputs(sample, model_meta)
    input_meta = _resolve_io(input_name, model_meta.get("inputs") or [], "input")
    output_meta = _resolve_io(output_name, model_meta.get("outputs") or [], "output")
    primary_input = str(input_meta["name"])
    selected_output = str(output_meta["name"])
    output_shape = tuple(int(dim) for dim in output_meta.get("shape") or ())

    sensitivity_names = _selected_sensitivity_inputs(
        primary_input, list(feeds), sensitivity_inputs
    )
    feeds_by_key = {"baseline": feeds}
    zero_input_by_key: dict[str, str] = {}
    for index, name in enumerate(sensitivity_names):
        zero_feeds = dict(feeds)
        zero_feeds[name] = np.zeros_like(feeds[name])
        key = f"zero_input_{index}"
        feeds_by_key[key] = zero_feeds
        zero_input_by_key[key] = name

    output_index = next(
        (
            index
            for index, item in enumerate(model_meta.get("outputs") or [])
            if item.get("name") == selected_output
        ),
        0,
    )
    onnx_outputs = _onnx_references(task_dir, feeds_by_key, output_index)

    # 尝试板端快速通道：先按配置，未配置时自动找空闲板
    if board is None and target_hw:
        try:
            from magnetar.board_util import select_board

            board = select_board(target_hw, board_pwd)
            if board is not None:
                print(
                    f"[SIMULATE] Auto-selected board {board['host']} "
                    f"({board.get('chip_type', '')})"
                )
        except Exception as exc:
            (sd / "board_select_failed.log").write_text(str(exc), encoding="utf-8")
            print(f"[SIMULATE] Board selection failed: {exc}, falling back to pulsar2 run")

    ax_outputs = None
    method = "pulsar2 run"
    if board is not None:
        try:
            ax_outputs = _run_on_board(
                task_dir, feeds_by_key, board, output_shape
            )
            method = f"board: {board['host']}"
        except Exception as exc:
            (sd / "board_fast_failed.log").write_text(str(exc), encoding="utf-8")
            print(f"[SIMULATE] Board fast path failed: {exc}, falling back to pulsar2 run")

    if ax_outputs is None:
        try:
            ax_outputs = _run_pulsar2(
                task_dir, feeds_by_key, pulsar_image, sd,
                selected_output, output_shape,
            )
        except Exception as exc:
            wrapped = MagnetarError("simulation_transient", f"Pulsar2 仿真失败: {exc}")
            log_error(task_dir, wrapped, stage="SIMULATE")
            raise wrapped from exc

    real_ax = ax_outputs["baseline"]
    metrics = {
        "cosine_similarity": cosine(onnx_outputs["baseline"], real_ax),
        "mae": float(np.mean(np.abs(onnx_outputs["baseline"] - real_ax))),
        "max_abs_diff": float(np.max(np.abs(onnx_outputs["baseline"] - real_ax))),
    }
    sensitivity = {}
    folded_inputs = []
    for key, input_name in zero_input_by_key.items():
        item = _input_sensitivity(
            onnx_outputs["baseline"], onnx_outputs[key],
            real_ax, ax_outputs[key],
        )
        sensitivity[input_name] = item
        if item["folded"]:
            folded_inputs.append(input_name)
    if sensitivity:
        metrics["input_sensitivity"] = sensitivity

    _write_report(sd, metrics, method=method)
    if folded_inputs:
        detail = ", ".join(
            f"{name}(ONNX={sensitivity[name]['onnx_real_vs_zero_cosine']:.6f}, "
            f"AX={sensitivity[name]['axmodel_real_vs_zero_cosine']:.6f})"
            for name in folded_inputs
        )
        summary = (
            f"AXMODEL 疑似折叠输入分支: {detail}；ONNX 对输入敏感而 AXMODEL 几乎不变。"
            "先设置 PULSAR2_QUANT_ALL_U16=1 重新编译；这是已板测通过的"
            "大动态范围 activation 规避方案。"
        )
        mark_stage(
            task_dir, "SIMULATE", status="blocked",
            metrics={
                "cosine_similarity": metrics["cosine_similarity"],
                "input_sensitivity": sensitivity,
            },
            summary=summary,
        )
        exc = MagnetarError("validation_mismatch", summary)
        log_error(task_dir, exc, stage="SIMULATE")
        raise exc

    mark_stage(
        task_dir, "SIMULATE",
        metrics={
            "cosine_similarity": metrics.get("cosine_similarity"),
            "mae": metrics.get("mae"),
            "max_abs_diff": metrics.get("max_abs_diff"),
            "input_sensitivity": sensitivity,
        },
        summary=f"SIMULATE cosine={metrics.get('cosine_similarity', 'N/A')}",
    )
    return metrics


def _safe_run_key(key: str) -> str:
    return re.sub(r"[^0-9A-Za-z_.-]", "_", key)


def _read_ax_outputs(root: Path, runs, output_shape) -> dict[str, np.ndarray]:
    from magnetar.io_format import read_ax_run_model_output

    result = {}
    for key in runs:
        result[key] = read_ax_run_model_output(
            root / _safe_run_key(key), output_shape
        )
    return result


def _run_on_board(task_dir: Path, feeds_by_key: Mapping[str, Mapping[str, np.ndarray]],
                  board: dict, output_shape: tuple[int, ...]) -> dict[str, np.ndarray]:
    """板端 ax_run_model 快速通道，批量执行基础样本和输入扰动样本。"""
    from magnetar.board_util import (
        acquire_board_lease, board_workdir, ensure_remote_infer,
        probe_board_env, release_board_lease, require_board_runtime,
        ssh, scp_to, scp_from,
    )
    from magnetar.io_format import write_ax_run_model_inputs

    try:
        ensure_remote_infer(board)
    except Exception as exc:
        print(f"[SIMULATE] ensure_remote_infer 失败（忽略，继续上板）: {exc}")

    sd = task_dir / "simulate"
    try:
        env = probe_board_env(board)
        (sd / "board_env.json").write_text(
            json.dumps(env, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        require_board_runtime(board, env, need_pyaxengine=False)
        ax_run_model = env["ax_run_model"]
        print(
            f"[SIMULATE] board env: chip={env['chip_type']} "
            f"ax_run_model={ax_run_model} pyaxengine={env['pyaxengine']}"
        )
    except Exception as exc:
        (sd / "board_env_probe_failed.log").write_text(str(exc), encoding="utf-8")
        print(f"[SIMULATE] board env probe failed: {exc}, fallback /opt/bin/ax_run_model")
        ax_run_model = "/opt/bin/ax_run_model"

    lease = acquire_board_lease(board, note=f"simulate {task_dir.name}")
    try:
        remote = board_workdir(lease, "work")
        ssh(board, f"mkdir -p {remote}/inputs {remote}/outputs")
        axmodel = task_dir / "compile" / "model.axmodel"
        scp_to(board, axmodel, f"{remote}/model.axmodel")

        local_inputs = sd / "board_inputs"
        local_inputs.mkdir(parents=True, exist_ok=True)
        for key, feed in feeds_by_key.items():
            run_key = _safe_run_key(key)
            input_dir = local_inputs / run_key
            write_ax_run_model_inputs(input_dir, feed)
            scp_to(board, input_dir, f"{remote}/inputs/{run_key}")

        for key in feeds_by_key:
            run_key = _safe_run_key(key)
            ssh(
                board,
                f"cd {remote} && "
                f"{ax_run_model} -m model.axmodel "
                f"-i inputs/{run_key} -o outputs/{run_key} "
                f"-l inputs/{run_key}/input_list.txt -w 0 -r 1",
                timeout=120,
            )

        scp_from(board, f"{remote}/outputs", sd / "board_outputs", recursive=True)
        return _read_ax_outputs(sd / "board_outputs", feeds_by_key, output_shape)
    finally:
        release_board_lease(lease)


def _run_pulsar2(task_dir: Path, feeds_by_key: Mapping[str, Mapping[str, np.ndarray]],
                 pulsar_image: str, sd: Path, output_name: str,
                 output_shape: tuple[int, ...]) -> dict[str, np.ndarray]:
    """Pulsar2 仿真（独立包本地执行，慢速回退）。"""
    from magnetar.io_format import read_pulsar2_run_output, write_pulsar2_run_input
    from magnetar.pulsar2_util import run_pulsar2

    result = {}
    model = task_dir / "compile" / "model.axmodel"
    for key, feed in feeds_by_key.items():
        run_key = _safe_run_key(key)
        input_dir = sd / "inputs" / run_key
        output_dir = sd / "outputs" / run_key
        input_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        for input_name, array in feed.items():
            write_pulsar2_run_input(input_dir, input_name, array)
        run_pulsar2(
            pulsar_image, str(task_dir.resolve()),
            f"pulsar2 run --model {model} --input_dir {input_dir} "
            f"--output_dir {output_dir}",
            timeout=900,
            log_file=sd / f"pulsar2_run_{run_key}.log",
        )
        result[key] = read_pulsar2_run_output(
            output_dir, output_name, output_shape
        )
    return result


def _write_report(sd: Path, metrics: dict, method: str):
    lines = ["# Simulate Report", "", f"Method: {method}", ""]
    for key, value in metrics.items():
        rendered = json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value
        lines.append(f"- {key}: {rendered}")
    text = "\n".join(lines) + "\n"
    (sd / "simulate_report.md").write_text(text, encoding="utf-8")
    (sd / "metrics.json").write_text(
        json.dumps(metrics, indent=2, ensure_ascii=False), encoding="utf-8"
    )
