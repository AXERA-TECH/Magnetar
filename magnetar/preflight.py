"""Preflight：不启动 Agent、不下载大文件，先做确定性检查与成本预览。

定位：把“明显跑不通 / 很贵”的情况在花 token 之前拦住，并给出下载清单、
路线提示与参考成本，让用户对“该不该跑、大概花多少”有预期。
只做本地检查；远程源 / LLM 等由 Agent 处理的场景给出提示而不是阻断。
"""
from __future__ import annotations

import shutil
from pathlib import Path

from magnetar.pulsar2_util import find_pulsar2_home
from magnetar.pulsar2_ref import NPU_MODES_BY_HARDWARE

SUPPORTED_HARDWARE = ("AX650", "AX630C", "AX620E", "AX620Q", "AX8860")


def _source_type(source: str) -> tuple[str, str]:
    """返回 (类型, 说明)。类型: onnx | directory | local | remote。"""
    sp = Path(source).expanduser()
    if sp.exists():
        if sp.is_dir():
            onnx_files = sorted(sp.glob("*.onnx"))
            if len(onnx_files) == 1:
                return "directory", f"目录含单 ONNX: {onnx_files[0].name}"
            if onnx_files:
                return "directory", f"目录含多个 ONNX: {[f.name for f in onnx_files]}"
            if (sp / "config.json").is_file():
                return "directory", "目录含 config.json（疑似 HF 权重，走 Agent 获取/路由）"
            return "directory", f"目录内容将交给 Agent 识别（{sp}）"
        if sp.suffix.lower() == ".onnx":
            return "onnx", f"本地 ONNX: {sp.name}"
        return "local", f"本地文件: {sp.name}（若为 PyTorch 权重需 EXPORT_SCRIPT 或 Agent 编写导出）"
    if source.startswith(("http://", "https://", "git@", "hf://")) \
            or "://" in source or "/" in source and not Path(source).suffix:
        return "remote", f"远程源: {source}（由 Agent 在线获取，无法离线验证）"
    return "unknown", f"路径不存在且无法识别: {source}"


def _check_pulsar2(cfg: dict, warnings: list[str], downloads: list[str]) -> None:
    variant = str(cfg.get("PULSAR2_PACKAGE") or "lite").lower()
    version = str(cfg.get("PULSAR2_VERSION") or "8.0")
    size_gb = {"lite": 0.9, "full": 5.2}.get(variant, 0.9)
    if str(cfg.get("PULSAR2_HOME") or "").strip():
        home = Path(str(cfg["PULSAR2_HOME"])).expanduser()
        if (home / "bin" / "pulsar2").is_file():
            return
        raise ValueError(f"PULSAR2_HOME={home} 下没有 bin/pulsar2，请检查解压目录")
    local = find_pulsar2_home(cfg)
    if local is not None:
        return
    downloads.append(
        f"Pulsar2 {version} 独立包（{variant} ≈ {size_gb} GB，"
        "ModelScope 优先/HF 兜底）")
    try:
        usage = shutil.disk_usage(Path.home() / ".cache")
        need = 8 << 30 if variant == "lite" else 20 << 30
        if usage.free < need:
            raise ValueError(
                f"磁盘可用空间不足: {usage.free / 2**30:.1f} GB，"
                f"下载并解压 {variant} 建议预留 ≥ {need / 2**30:.0f} GB")
    except OSError:
        pass


def _check_sdk_lang(cfg: dict, warnings: list[str], downloads: list[str]) -> None:
    lang = str(cfg.get("SDK_LANG") or "both").lower()
    if lang in ("cpp", "both") and not shutil.which("cmake"):
        warnings.append("SDK 含 C++，但本机未找到 cmake（Agent 交叉编译前会再校验）")
    if lang in ("cpp", "both"):
        downloads.append("芯片 BSP/runtime 与交叉编译器（首次按 TARGET_HARDWARE 自动下载）")


def _module_available(name: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(name) is not None


def _route_hint(source_type: str, source: str, cfg: dict,
                warnings: list[str]) -> str | None:
    if source_type == "onnx":
        if not _module_available("onnx") or not _module_available("onnxruntime"):
            warnings.append("当前解释器未装 onnx/onnxruntime，ONNX 校验会放到任务环境执行")
        return "general"
    if source_type == "directory":
        origin = Path(source).expanduser()
        if (origin / "config.json").is_file():
            try:
                from magnetar.stages.llm import classify
                route = classify(origin, source=str(source),
                                 model_name=str(cfg.get("MODEL_NAME") or ""))
                return route.get("route", "general")
            except Exception:  # noqa: BLE001
                pass
    return None


def run_preflight(cfg: dict, project_root: Path) -> dict:
    """执行本地检查，返回 {ok, errors, warnings, downloads, notes, stages, estimates}。"""
    errors: list[str] = []
    warnings: list[str] = []
    downloads: list[str] = []
    notes: list[str] = []

    source = str(cfg.get("SOURCE") or "").strip()
    if not source:
        errors.append("缺少 SOURCE（先用 ./magnetar init 或 run SOURCE=... 提供）")
        return {"ok": False, "errors": errors, "warnings": warnings,
                "downloads": downloads, "notes": notes,
                "source_type": "unknown", "stages": [],
                "estimates": {"runtime": "—", "cost": "—"}}

    source_type, desc = _source_type(source)
    if source_type == "unknown":
        errors.append(desc)
    elif source_type == "onnx":
        notes.append(f"✓ {desc}")
    elif source_type == "local":
        warnings.append(desc)
    else:
        notes.append(f"ℹ {desc}")

    target = str(cfg.get("TARGET_HARDWARE") or "").strip() or "AX650"
    target = target.upper()
    npu_mode = str(cfg.get("NPU_MODE") or "NPU1").upper()
    if target not in SUPPORTED_HARDWARE:
        warnings.append(f"TARGET_HARDWARE={target} 不在内置清单 {SUPPORTED_HARDWARE} 内，"
                        "将按用户配置原样交给 Agent/Pulsar2")
    allowed_modes = NPU_MODES_BY_HARDWARE.get(target)
    if allowed_modes and npu_mode not in allowed_modes:
        errors.append(
            f"NPU_MODE={npu_mode} 不适用于 {target}；"
            f"可选 {'/'.join(sorted(allowed_modes))}")
    notes.append(f"目标芯片: {target}")
    notes.append(f"NPU 模式: {npu_mode}")

    try:
        _check_pulsar2(cfg, warnings, downloads)
    except ValueError as exc:
        errors.append(str(exc))
    _check_sdk_lang(cfg, warnings, downloads)

    route = _route_hint(source_type, source, cfg, warnings)
    if route == "llm":
        notes.append("模型疑似 LLM/自回归：走 ax-llm（llm_build2）路径，耗时以小时计")
    elif source_type == "remote":
        notes.append("远程源由 Agent 获取并判定 general/llm 路由；"
                     "私有仓库需 HF_TOKEN")

    try:
        from magnetar.recipes import match_recipe
        hit = match_recipe(
            source=source,
            model_name=str(cfg.get("MODEL_NAME") or ""),
            route=route or "general")
        if hit:
            rec = hit["recipe"]
            notes.append(
                f"命中配方: {hit['name']}（{rec.get('family', '')}）— "
                "Agent 将按配方 export/compile 指引执行")
        elif str(cfg.get("ALLOW_EXPLORE") or "true").lower() \
                not in ("1", "true", "yes"):
            warnings.append(
                "未命中任何配方且 ALLOW_EXPLORE=false：Agent 会先暂停询问是否继续")
    except Exception:
        pass

    auto = str(cfg.get("AUTO_APPROVE", "")).lower() in ("1", "true", "yes")
    if not auto and not str(cfg.get("CALIBRATION_DIR") or "").strip():
        warnings.append("未提供 CALIBRATION_DIR，且 AUTO_APPROVE=false："
                        "随机扰动校准等确认点会暂停等用户")

    task_dir = str(cfg.get("TASK_DIR") or "").strip()
    if task_dir:
        td = Path(task_dir).expanduser()
        state_path = td / ".magnetar-state.json"
        if state_path.is_file():
            try:
                from magnetar.checkpoint import resume_brief
                brief = resume_brief(td)
                notes.append(
                    f"Checkpoint: 可复用 {brief['valid'] or '无'}；"
                    f"已失效 {brief['stale'] or '无'}；"
                    f"未记录 {brief['missing'] or '无'}")
                if brief["last_failure"]:
                    last = brief["last_failure"]
                    notes.append(
                        f"上次失败: {last['stage']}（{last['code']}，"
                        f"第 {last['attempts']} 次）— 建议用 --resume 续跑")
            except Exception:
                notes.append(f"检测到已有任务状态: {state_path}")

    if downloads:
        notes.append("首次运行下载清单: " + "; ".join(downloads))
    if not downloads:
        notes.append("无需额外大文件下载")

    if source_type in ("onnx", "directory"):
        runtime_note = "本地 ONNX 通用路径约 10–40 分钟（编译为主）"
    else:
        runtime_note = "远程源需先下载（大小未知），通用模型编译约 10–40 分钟"
    estimates = {
        "runtime": runtime_note + "；LLM/远程大模型以小时计",
        "cost": "参考仓库实测（2026-08）：通用模型约 14 分钟 / ≈¥0.3；"
                "Qwen3-0.6B 约 5.1 h / ≈¥0.9（缓存命中 98%+）",
    }
    return {
        "ok": not errors,
        "errors": errors, "warnings": warnings, "downloads": downloads,
        "notes": notes, "source_type": source_type,
        "stages": ["INIT", "ACQUIRE", "EXPORT", "TOOLCHAIN", "COMPILE",
                   "SIMULATE", "SDK-GEN", "RUNONBOARD", "PACKAGE"],
        "estimates": estimates,
    }


def print_preflight(result: dict, project_root: Path) -> None:
    print("\n" + "=" * 60)
    print("  Preflight（本地检查，不启动 Agent）")
    print("=" * 60)
    if result["errors"]:
        for e in result["errors"]:
            print(f"  ❌ {e}")
    if result["warnings"]:
        for w in result["warnings"]:
            print(f"  ⚠ {w}")
    for n in result["notes"]:
        print(f"  {n}")
    print(f"  预计耗时: {result['estimates']['runtime']}")
    print(f"  参考成本: {result['estimates']['cost']}")
    rc = project_root / ".magnetarrc"
    print(f"  配置位置: {rc}" + ("" if rc.is_file() else "（未创建，可先 ./magnetar init）"))
    print("=" * 60)
