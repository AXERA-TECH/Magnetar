"""产物级 Checkpoint + 失败现场固化。

目标：让“断点续跑”变成确定性判断，而不是靠 Agent 自觉：

1. 每个阶段完成时，``state.mark_stage`` 自动记录该阶段的
   ``stage_fingerprints[stage] = {inputs, outputs}`` 指纹；
2. ``is_up_to_date(task_dir, stage)`` 用当前输入/产物与记录比对：
   配置或源文件变了 → 该阶段及下游视为失效，需要重跑；
   什么都没变 → 可直接复用，省掉重复 EXPORT/COMPILE；
3. ``record_failure(...)`` 把失败现场（错误码/消息/日志路径/提示/尝试次数）
   固化成 ``TASK_DIR/.magnetar-failures/<stage>.json`` 与 state.last_failure，
   ``resume_brief()`` 把“哪些能复用、哪些失效、上次卡在哪”汇总成一段
   给 Agent/用户的简报。

指纹只读 stat（路径/大小/mtime），不读大文件内容，成本可忽略。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

from magnetar.stages.state import STATE_NAME, load as load_state, save as save_state

STAGE_ORDER = [
    "INIT", "ACQUIRE", "EXPORT", "TOOLCHAIN", "COMPILE",
    "SIMULATE", "SDK-GEN", "RUNONBOARD", "PACKAGE",
]
FAILURE_DIR = ".magnetar-failures"

# 各阶段参与指纹的配置键（只取影响产物的键，不含 BOARD_PASSWORD 等秘密）
_CFG_KEYS = {
    "INIT": ["SOURCE", "TARGET_HARDWARE", "MODEL_NAME"],
    "ACQUIRE": ["SOURCE", "MODEL_NAME"],
    "EXPORT": ["SOURCE", "MODEL_NAME", "EXPORT_SCRIPT", "CALIBRATION_DIR",
               "TARGET_HARDWARE"],
    "TOOLCHAIN": ["TARGET_HARDWARE", "PULSAR2_HOME", "PULSAR2_VERSION",
                  "PULSAR2_PACKAGE", "PULSAR2_SOURCE", "PULSAR2_URL",
                  "SDK_LANG", "NPU_MODE"],
    "COMPILE": ["TARGET_HARDWARE", "MODEL_NAME", "PULSAR2_BACKEND",
                "PULSAR2_VERSION", "PULSAR2_PACKAGE", "NPU_MODE"],
    "SIMULATE": ["TARGET_HARDWARE", "BOARD", "MODEL_NAME"],
    "SDK-GEN": ["SDK_LANG", "MODEL_NAME"],
    "RUNONBOARD": ["BOARD", "TARGET_HARDWARE", "MODEL_NAME"],
    "PACKAGE": ["MODEL_NAME", "SDK_LANG"],
}

_INPUT_PATHS = {
    "INIT": [],
    "ACQUIRE": [],
    "EXPORT": [],
    "TOOLCHAIN": [],
    "COMPILE": ["export/model.onnx", "export/model_meta.json",
                "export/calib_data", "compile/pulsar2_config.json"],
    "SIMULATE": ["compile/model.axmodel", "export/model_meta.json",
                 "export/sample_input.npy"],
    "SDK-GEN": ["export/model_meta.json", "origin/model_flow.json"],
    "RUNONBOARD": ["package"],
    "PACKAGE": ["compile/model.axmodel", "sdk/python", "sdk/cpp",
                "simulate/metrics.json"],
}

_OUTPUT_PATHS = {
    # task.md/analysis 会被后续阶段持续追加，不能作为 INIT 指纹
    "INIT": ["config.json"],
    "ACQUIRE": ["origin"],
    "EXPORT": ["export/model.onnx", "export/model_meta.json",
               "export/export_report.md", "export/calib_data"],
    "TOOLCHAIN": ["config.json"],
    "COMPILE": ["compile/model.axmodel", "compile/compile_report.md"],
    "SIMULATE": ["simulate/metrics.json", "simulate/simulate_report.md"],
    "SDK-GEN": ["sdk/python", "sdk/cpp"],
    "RUNONBOARD": ["runonboard/runonboard_report.md"],
    "PACKAGE": ["package"],
}


def _task_cfg(task_dir: Path) -> dict:
    p = task_dir / "config.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _rel(task_dir: Path, p: Path) -> str:
    try:
        return str(p.relative_to(task_dir))
    except ValueError:
        return str(p)


def _entries(task_dir: Path, paths: list[str]) -> list[dict]:
    """收集路径（文件/目录递归）的 stat 摘要，用于指纹。"""
    out: list[dict] = []
    for rel in paths:
        p = task_dir / rel
        if not p.exists():
            continue
        if p.is_dir():
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs
                                 if d not in ("__pycache__", ".git"))
                for name in sorted(files):
                    fp = Path(root) / name
                    try:
                        st = fp.stat()
                    except OSError:
                        continue
                    out.append({"p": _rel(task_dir, fp),
                                "s": st.st_size, "m": st.st_mtime_ns})
        else:
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({"p": _rel(task_dir, p), "s": st.st_size,
                        "m": st.st_mtime_ns})
    return out


def _external_package_desc(task_dir: Path) -> dict | None:
    backend = _task_cfg(task_dir).get("PULSAR2_BACKEND") or ""
    if not backend.startswith("pkg:"):
        return None
    home = Path(backend[4:])
    for rel in ("bin/pulsar2", "pulsar2/axnn/yamain/main.py"):
        p = home / rel
        if p.is_file():
            st = p.stat()
            return {"path": str(p), "s": st.st_size, "m": st.st_mtime_ns}
    return {"path": str(home), "s": 0, "m": 0}


def compute_stage_fingerprint(task_dir: Path | str, stage: str,
                              kind: str) -> str | None:
    """计算阶段输入/输出指纹；映射缺失返回 None。"""
    if stage not in STAGE_ORDER:
        return None
    task_dir = Path(task_dir)
    cfg = _task_cfg(task_dir)
    keys = _CFG_KEYS.get(stage, [])
    cfg_snap = {k: cfg.get(k) for k in keys
                if cfg.get(k) not in (None, "")}
    paths = _OUTPUT_PATHS.get(stage, []) if kind == "outputs" \
        else _INPUT_PATHS.get(stage, [])
    payload: dict = {"cfg": cfg_snap,
                     "desc": _entries(task_dir, paths)}
    if stage == "TOOLCHAIN" and kind == "outputs":
        desc = _external_package_desc(task_dir)
        if desc:
            payload["backend"] = desc
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def is_up_to_date(task_dir: Path | str, stage: str) -> bool:
    """该阶段已记录且输入/产物都没变 → 可直接复用。"""
    state = load_state(task_dir)
    rec = state.get("stage_fingerprints", {}).get(stage)
    if not rec:
        return False
    try:
        return (rec.get("inputs") == compute_stage_fingerprint(task_dir, stage, "inputs")
                and rec.get("outputs") == compute_stage_fingerprint(task_dir, stage, "outputs"))
    except Exception:
        return False


def record_failure(task_dir: Path | str, stage: str, *,
                   message: str = "", code: str | None = None,
                   hints: list[str] | None = None,
                   log_files: list[str] | None = None) -> dict:
    """固化失败现场：写 .magnetar-failures/<stage>.json + state.last_failure + attempts。"""
    task_dir = Path(task_dir)
    task_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now().isoformat(timespec="seconds")
    state = load_state(task_dir)
    attempts = dict(state.get("attempts", {}))
    attempts[stage] = int(attempts.get(stage, 0)) + 1
    rec = {
        "stage": stage, "ts": now, "code": code or "unknown",
        "message": message[:2000], "attempts": attempts[stage],
        "hints": hints or [], "log_files": log_files or [],
    }
    fail_dir = task_dir / FAILURE_DIR
    fail_dir.mkdir(parents=True, exist_ok=True)
    (fail_dir / f"{stage}.json").write_text(
        json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")
    with (fail_dir / "failures.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    save_state(task_dir, status="blocked", stage=stage,
               attempts=attempts, last_failure=rec,
               stage_status={**state.get("stage_status", {}), stage: "blocked"})
    return rec


def resume_brief(task_dir: Path | str) -> dict:
    """汇总 checkpoint 状态 + 上次失败，供 Agent/用户续跑参考。"""
    task_dir = Path(task_dir)
    state = load_state(task_dir)
    valid, stale, missing = [], [], []
    chain_ok = True
    for stage in STAGE_ORDER:
        status = state.get("stage_status", {}).get(stage)
        if status == "skipped":
            continue  # 显式跳过（如 BOARD 未配置）不阻断下游
        if not chain_ok:
            stale.append(stage)
            continue
        if stage not in state.get("stage_fingerprints", {}):
            missing.append(stage)
            chain_ok = False
        elif is_up_to_date(task_dir, stage):
            valid.append(stage)
        else:
            stale.append(stage)
            chain_ok = False
    last = state.get("last_failure")
    lines = [f"Checkpoint: 可复用 {valid or '无'}；已失效 {stale or '无'}；"
             f"未记录 {missing or '无'}"]
    if last:
        lines.append(
            f"上次失败: {last.get('stage')}（{last.get('code')}，"
            f"第 {last.get('attempts')} 次）: {str(last.get('message'))[:160]}")
        if last.get("hints"):
            lines.append("建议: " + "; ".join(last["hints"]))
    return {"valid": valid, "stale": stale, "missing": missing,
            "last_failure": last, "text": "\n".join(lines)}
