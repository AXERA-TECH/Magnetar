"""STATE: 轻量结构化任务状态（.magnetar-state.json）。

相比 task.md（人类可读的追加式审计），state 文件只保留：
- 当前阶段与状态（INIT/ACQUIRE/EXPORT/.../PUBLISH）
- 关键产物路径
- 一句话摘要与关键指标

Agent 的进度判断、断点续跑、阶段汇报都应优先读取本文件，避免全量读 task.md /
analysis.md / 各阶段报告。所有 stage 函数收尾时自动调用 ``mark_stage``。
可回放的追加式审计流见 .magnetar-events.jsonl（magnetar/stages/events.py），
``mark_stage`` 会自动写入 stage / artifact / metric 事件。
"""
import json
from datetime import datetime
from pathlib import Path


STATE_NAME = ".magnetar-state.json"


def load(task_dir: Path | str) -> dict:
    """读取任务状态；文件不存在或损坏时返回空初始状态。"""
    p = Path(task_dir) / STATE_NAME
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"stage": "INIT", "status": "running", "artifacts": {}, "metrics": {}, "summary": ""}


def save(task_dir: Path | str, **updates) -> dict:
    """更新并写回状态文件，返回最新状态。"""
    task_dir = Path(task_dir)
    task_dir.mkdir(parents=True, exist_ok=True)
    state = load(task_dir)
    state.update(updates)
    state["updated_at"] = datetime.now().isoformat(timespec="seconds")
    (task_dir / STATE_NAME).write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return state


def mark_stage(task_dir: Path | str, stage: str, status: str = "done",
               artifacts: dict | None = None, metrics: dict | None = None,
               summary: str = "") -> dict:
    """标记阶段完成并合并产物/指标；summary 只放一句话，详细内容落盘到对应报告。"""
    task_dir = Path(task_dir)
    current = load(task_dir)
    added_artifacts = {
        k: v for k, v in (artifacts or {}).items()
        if k not in current.get("artifacts", {})
    }
    added_metrics = {
        k: v for k, v in (metrics or {}).items()
        if k not in current.get("metrics", {})
    }
    updates: dict = {"stage": stage, "status": status}
    stage_status = dict(current.get("stage_status", {}))
    stage_status[stage] = status
    updates["stage_status"] = stage_status
    if artifacts:
        merged = dict(current.get("artifacts", {}))
        merged.update(artifacts)
        updates["artifacts"] = merged
    if metrics:
        merged = dict(current.get("metrics", {}))
        merged.update(metrics)
        updates["metrics"] = merged
    if summary:
        updates["summary"] = summary
    # 阶段成功完成时自动记录产物级指纹（供 is_up_to_date / resume_brief 使用）
    if status == "done":
        stage_fps = dict(current.get("stage_fingerprints", {}))
        try:
            from magnetar.checkpoint import compute_stage_fingerprint
            stage_fps[stage] = {
                "inputs": compute_stage_fingerprint(task_dir, stage, "inputs"),
                "outputs": compute_stage_fingerprint(task_dir, stage, "outputs"),
                "recorded_at": datetime.now().isoformat(timespec="seconds"),
            }
        except Exception:
            pass
        updates["stage_fingerprints"] = stage_fps
    result = save(task_dir, **updates)
    # 阶段成功后清除同阶段的失败现场，避免 resume_brief 显示过期失败
    if status == "done":
        after = load(task_dir)
        if after.get("last_failure", {}).get("stage") == stage:
            after.pop("last_failure", None)
            after["updated_at"] = datetime.now().isoformat(timespec="seconds")
            (task_dir / STATE_NAME).write_text(
                json.dumps(after, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8")

    # 事件日志：首次写入时先补 task/start，随后按差异记录 stage / artifact / metric
    from magnetar.stages.events import EVENT_LOG_NAME, log_event
    if not (task_dir / EVENT_LOG_NAME).is_file():
        log_event(task_dir, "task/start", stage=stage)
    event_type = {"blocked": "stage/blocked", "skipped": "stage/skipped"}.get(status, "stage/done")
    log_event(task_dir, event_type, stage=stage, status=status, summary=summary)
    for key, value in added_artifacts.items():
        log_event(task_dir, "artifact/created", stage=stage, key=key, path=str(value))
    for key, value in added_metrics.items():
        log_event(task_dir, "metric/recorded", stage=stage, key=key, value=value)
    # 阻塞/失败：自动固化失败现场（attempts + .magnetar-failures/<stage>.json）
    if status == "blocked":
        try:
            from magnetar.checkpoint import record_failure
            record_failure(task_dir, stage, message=summary or "阶段阻塞",
                           code="blocked")
        except Exception:
            pass
    return result
