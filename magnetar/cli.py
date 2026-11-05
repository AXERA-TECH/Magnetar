"""Magnetar CLI（交互式 init + Agent 启动器）。

用法:
    python -m magnetar.cli init [KEY=VALUE ...] [--yes]
    python -m magnetar.cli run [KEY=VALUE ...] [--agent codex|opencode|claude]
                               [--dry-run] [--skip-preflight]

设计定位：仓库的执行主体是 Agent（按 workflows/magnetar.yaml + AGENTS.md 推进），
CLI 只做“收集参数 → 生成任务 → 启动/打印给 Agent → 用户看进度”。
bin/magnetar 的 init/run/dry-run 子命令即转发到这里。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_RC_KEYS = (
    "SOURCE", "TARGET_HARDWARE", "MODEL_NAME", "TASK_DIR", "BOARD",
    "BOARD_PASSWORD", "SDK_LANG", "AUTO_APPROVE", "MODE", "PULSAR2_HOME",
    "RECIPE", "ALLOW_EXPLORE",
)


def parse_keyvals(argv: list[str]) -> dict:
    """把 ``KEY=VALUE`` 参数解析成 dict，跳过其它选项。"""
    kv = {}
    for arg in argv:
        if "=" in arg and not arg.startswith("-"):
            k, _, v = arg.partition("=")
            if re.match(r"^[A-Z_]+$", k):
                kv[k] = v
    return kv


def _ask(prompt: str, default: str = "", *, choices: tuple[str, ...] | None = None,
         allow_empty: bool = False) -> str:
    while True:
        suffix = f" [{default}]" if default else ""
        if choices:
            suffix = f" ({'/'.join(choices)})" + (f" [{default}]" if default else "")
        try:
            raw = input(f"{prompt}{suffix}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消")
            raise SystemExit(130)
        value = raw or default
        if not value and not allow_empty:
            print("  ⚠ 该项不能为空")
            continue
        if choices and value not in choices:
            print(f"  ⚠ 请输入 {'/'.join(choices)} 之一")
            continue
        return value


def _read_rc(project_root: Path) -> dict:
    cfg: dict[str, str] = {}
    rc = project_root / ".magnetarrc"
    if rc.is_file():
        for line in rc.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"^(\w+)\s*=\s*(.*)", line)
            if m:
                cfg[m.group(1)] = m.group(2).strip()
    return cfg


def _write_rc(project_root: Path, cfg: dict, *, force: bool = False) -> Path:
    rc = project_root / ".magnetarrc"
    if rc.exists() and not force:
        raise FileExistsError(
            f"{rc} 已存在；如要覆盖请运行 ./magnetar init --force")
    template = (REPO_ROOT / ".magnetarrc.example").read_text(encoding="utf-8")
    lines = []
    for line in template.splitlines():
        m = re.match(r"^([A-Z_]+)\s*=\s*(.*)$", line)
        if m and m.group(1) in cfg:
            lines.append(f"{m.group(1)}={cfg[m.group(1)]}")
        else:
            lines.append(line)
    extra = {k: v for k, v in cfg.items()
             if k not in _RC_KEYS and v not in (None, "")}
    if extra:
        lines.append("")
        lines.append("# CLI 扩展项")
        for k, v in extra.items():
            lines.append(f"{k}={v}")
    rc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rc


def _preview(cfg: dict, project_root: Path) -> None:
    print("\n" + "=" * 60)
    print("  将写入 .magnetarrc：")
    print("=" * 60)
    labels = {
        "SOURCE": "模型来源", "TARGET_HARDWARE": "目标芯片",
        "MODEL_NAME": "模型名", "BOARD": "AX 板（留空跳过板端验证）",
        "SDK_LANG": "SDK 语言", "AUTO_APPROVE": "自动批准",
        "CALIBRATION_DIR": "真实校准数据目录（可选）",
        "EXPORT_SCRIPT": "PyTorch 导出脚本（可选）",
        "RECIPE": "模型配方",
        "ALLOW_EXPLORE": "允许探索非配方模型",
    }
    for k, v in cfg.items():
        if v in (None, "") or k in ("BOARD_PASSWORD", "PULSAR2_HOME"):
            continue
        label = labels.get(k, k)
        print(f"  {label}: {v}")
    print(f"  写入位置: {project_root / '.magnetarrc'}")
    print(f"  工作目录: {project_root / 'todos/work/'}")
    print("\n  环境提示:")
    print("    - Pulsar2：未设置 PULSAR2_HOME 时自动获取 8.0 *_package.tar.gz")
    if (cfg.get("SDK_LANG") or "both").lower() in ("cpp", "both"):
        print("    - C++ SDK 需要 CMake 3.15+，BSP 按芯片自动下载")
    print("    - 不需要 Docker")


def _yes(prompt: str) -> bool:
    try:
        return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print("\n已取消")
        raise SystemExit(130)


def cmd_init(argv: list[str], project_root: Path) -> int:
    kv = parse_keyvals(argv)
    force = "--force" in argv
    yes = "--yes" in argv
    old = _read_rc(project_root)
    defaults = {**old, **kv}
    interactive = sys.stdin.isatty() and not yes
    recipe = ""
    for i, a in enumerate(argv):
        if a == "--recipe" and i + 1 < len(argv):
            recipe = argv[i + 1]
    if any(a in ("-h", "--help") for a in argv):
        print("用法: ./magnetar init [KEY=VALUE ...] [--recipe yolov8n|mobilenet_v2] "
              "[--force] [--yes]")
        return 0
    if not recipe:
        recipe = defaults.get("RECIPE") or ""
    if interactive:
        choice = _ask("内置配方（yolov8n/mobilenet_v2，回车跳过）",
                      recipe, allow_empty=True)
        recipe = choice if choice else ""
    if recipe:
        from magnetar.recipes import load_recipe
        rec = load_recipe(recipe)
        for k in ("SOURCE", "MODEL_NAME"):
            if k not in kv:
                defaults.pop(k, None)
        for k, v in rec.get("defaults", {}).items():
            if v not in (None, ""):
                defaults.setdefault(k, str(v))

    source = defaults.get("SOURCE") or ""
    if interactive:
        source = _ask(
            "模型来源（本地 .onnx，或 PyTorch 导出脚本目录配 EXPORT_SCRIPT）",
            source, allow_empty=True)
    if not source and not interactive:
        raise SystemExit("缺少 SOURCE：./magnetar init SOURCE=/path/to/model.onnx [--yes]")
    if source:
        p = Path(source).expanduser()
        if not p.exists():
            print(f"  ⚠ 警告：{source} 当前不存在（init 只记录路径，不校验内容）")

    target = defaults.get("TARGET_HARDWARE") or "AX650"
    if interactive:
        target = _ask("目标芯片", target,
                      choices=("AX650", "AX630C", "AX620E", "AX620Q", "AX8860"))
    npu_mode = defaults.get("NPU_MODE") or "NPU1"
    if interactive and target == "AX8860":
        npu_mode = _ask("AX8860 NPU 模式", npu_mode,
                        choices=("NPU1", "NPU2", "NPU4"))
    sdk = (defaults.get("SDK_LANG") or "both").lower()
    if interactive:
        sdk = _ask("SDK 语言", sdk, choices=("python", "cpp", "both"))
    board = defaults.get("BOARD") or ""
    if interactive:
        board = _ask("AX 板（user@host[:port]，留空跳过）", board, allow_empty=True)
    export_script = defaults.get("EXPORT_SCRIPT") or ""
    if interactive:
        export_script = _ask(
            "PyTorch 导出脚本（定义 build()；用 ONNX 时留空）",
            export_script, allow_empty=True)
    calib = defaults.get("CALIBRATION_DIR") or ""
    if interactive:
        calib = _ask(
            "真实校准数据目录（含 .npy；留空=随机扰动兜底）",
            calib, allow_empty=True)
    auto = str(defaults.get("AUTO_APPROVE") or "false").lower()
    if interactive:
        ans = _ask("精度门禁等 STOP 点是否自动放行", "n" if auto in ("false", "") else "y",
                   choices=("y", "n"))
        auto = "true" if ans == "y" else "false"

    model_name = defaults.get("MODEL_NAME") or (
        Path(source).stem if source and Path(source).suffix else "")
    allow_explore = str(defaults.get("ALLOW_EXPLORE") or "true").lower()
    cfg = {
        "SOURCE": source,
        "TARGET_HARDWARE": target,
        "NPU_MODE": npu_mode,
        "MODEL_NAME": model_name,
        "TASK_DIR": defaults.get("TASK_DIR") or "",
        "BOARD": board,
        "BOARD_PASSWORD": defaults.get("BOARD_PASSWORD") or "123456",
        "SDK_LANG": sdk,
        "AUTO_APPROVE": auto,
        "MODE": defaults.get("MODE") or "full",
        "PULSAR2_HOME": defaults.get("PULSAR2_HOME") or "",
        "CALIBRATION_DIR": calib,
        "EXPORT_SCRIPT": export_script,
        "RECIPE": recipe,
        "ALLOW_EXPLORE": "true" if allow_explore in ("1", "true", "yes") else "false",
    }
    _preview(cfg, project_root)
    rc_exists = (project_root / ".magnetarrc").exists()
    if rc_exists and interactive and not force:
        if not _yes("已存在 .magnetarrc，覆盖？"):
            print("已取消")
            return 130
    if interactive and not _yes("写入并继续？"):
        print("已取消")
        return 130
    try:
        rc = _write_rc(project_root, cfg, force=force)
    except FileExistsError as exc:
        print(str(exc))
        return 1
    print(f"\n✅ .magnetarrc 已写入: {rc}")
    print("下一步：")
    print("  ./magnetar run                # 启动 Agent 执行流水线")
    print("  ./magnetar run --dry-run      # 先看任务提示（不启动 Agent）")
    print("  ./magnetar monitor            # 实时看进度（另开终端）")
    return 0


AGENT_COMMANDS = {
    "codex": ["codex", "exec"],
    "opencode": ["opencode", "run"],
    "claude": ["claude", "-p"],
}


def build_agent_prompt(cfg: dict, project_root: Path) -> str:
    """生成给 Agent 的完整任务提示（与 README/AGENTS 约定的流程一致）。"""
    rows = []
    for key in ("SOURCE", "TARGET_HARDWARE", "NPU_MODE", "MODEL_NAME", "TASK_DIR",
                "BOARD", "SDK_LANG", "AUTO_APPROVE", "CALIBRATION_DIR",
                "EXPORT_SCRIPT", "RECIPE", "ALLOW_EXPLORE", "PULSAR2_VERSION"):
        v = cfg.get(key)
        if v not in (None, ""):
            rows.append(f"- {key}={v}")
    config_text = "\n".join(rows) if rows else "- 配置见 .magnetarrc"
    prompt = (
        "请以 Magnetar Agent 身份完成以下模型到 AX 芯片的转换任务。\n"
        f"- 项目根目录: {project_root}（配置文件: {project_root / '.magnetarrc'}）\n"
        "- 先读项目内 AGENTS.md 与 .codex/skills/magnetar/SKILL.md；\n"
        "- 按 10 阶段严格推进：INIT → ACQUIRE → EXPORT → TOOLCHAIN → COMPILE → "
        "SIMULATE → SDK-GEN → RUNONBOARD → PACKAGE；\n"
        "- 任务参数写入 .magnetarrc，INIT 时固化为 TASK_DIR/config.json；"
        "每阶段更新 task.md / analysis.md / .magnetar-state.json；\n"
        "- 遇到 STOP 点（SOURCE/TARGET 缺失、对分失败、精度不达标、需要凭据等）"
        "先暂停询问我，不要擅自跳过；\n"
        "- 完成后汇报：交付包路径、关键指标（axmodel 大小 / cosine / 延迟）、"
        "每个阶段的产物位置。\n"
        "任务配置：\n"
        f"{config_text}"
    )
    recipe = str(cfg.get("RECIPE") or "").strip()
    if recipe:
        try:
            from magnetar.recipes import load_recipe
            rec = load_recipe(recipe)
            prompt += (
                f"\n该任务已指定配方 {recipe}（{rec.get('title', '')}）："
                "严格按配方 export/compile/calibration/known_issues 字段执行；"
                "如需偏离配方，先说明原因并暂停确认。"
            )
        except Exception:
            prompt += f"\n配方 {recipe} 无法加载：请先检查 recipes/{recipe}.json。"
    elif str(cfg.get("ALLOW_EXPLORE") or "true").lower() \
            not in ("1", "true", "yes"):
        prompt += (
            "\nALLOW_EXPLORE=false：若模型未命中 recipes/ 中任一配方，"
            "先暂停询问用户是否继续探索，不要擅自尝试。"
        )
    return prompt


def _launch_agent(prompt: str, project_root: Path, agent: str) -> int:
    base = AGENT_COMMANDS.get(agent)
    if not base:
        print(f"未知 Agent 类型: {agent}（可选: {', '.join(AGENT_COMMANDS)}）")
        return 2
    if not shutil.which(base[0]):
        print(f"未找到 {base[0]} 可执行文件，以下任务提示请直接粘贴给 Agent：\n")
        print(prompt)
        return 0
    cwd = project_root if (project_root / "AGENTS.md").is_file() else REPO_ROOT
    print(f"启动 {agent} …（可在另一终端 ./magnetar monitor 看进度）")
    if cwd != project_root:
        print(f"（在 Magnetar 仓库 {REPO_ROOT} 内启动，以读取 AGENTS.md 与 skill）")
    proc = subprocess.run([*base, prompt], cwd=str(cwd))
    return proc.returncode


def cmd_run(argv: list[str], project_root: Path) -> int:
    if any(a in ("-h", "--help") for a in argv):
        print("用法: ./magnetar run [KEY=VALUE ...] [--agent codex|opencode|claude] "
              "[--dry-run] [--skip-preflight]")
        return 0
    rest = list(argv)
    agent = "codex"
    kv = {}
    resume = "--resume" in argv
    while rest:
        arg = rest.pop(0)
        if arg == "--agent" and rest:
            agent = rest.pop(0)
        elif arg == "--yes":
            pass
        elif arg in ("--resume", "--dry-run"):
            pass
        else:
            kv.update(parse_keyvals([arg]))
    from magnetar.config import load_config
    cfg = load_config(project_root)
    cfg.update({k: v for k, v in kv.items() if v not in (None, "")})
    from magnetar.preflight import print_preflight, run_preflight
    pf = run_preflight(cfg, project_root)
    print_preflight(pf, project_root)
    if pf["errors"] and "--skip-preflight" not in argv:
        print("❌ Preflight 未通过：请先修正上述问题，或加 --skip-preflight 强制交给 Agent")
        return 1
    prompt = build_agent_prompt(cfg, project_root)
    if resume:
        td = Path(cfg.get("TASK_DIR") or "").expanduser()
        if td.is_dir() and (td / ".magnetar-state.json").is_file():
            try:
                from magnetar.checkpoint import resume_brief
                prompt += "\n" + resume_brief(td)["text"]
            except Exception:
                pass
        else:
            prompt += (
                "\n任务可能已中断：若 TASK_DIR/.magnetar-state.json 存在，"
                "先读取状态并从对应阶段继续（不要从头重跑已完成阶段）。"
            )
    if "--dry-run" in argv:
        print("\n--- 交给 Agent 的任务提示 ---\n")
        print(prompt)
        print("\n（dry-run：不启动 Agent）")
        return 0
    if "--skip-preflight" in argv:
        print("已跳过 Preflight（--skip-preflight）")
    return _launch_agent(prompt, project_root, agent)


def cmd_list_recipes(argv: list[str], project_root: Path) -> int:
    if any(a in ("-h", "--help") for a in argv):
        print("用法: ./magnetar list-recipes")
        return 0
    from magnetar.recipes import list_recipes
    print(f"{'名称':<18}{'类型':<16}{'说明'}")
    print("-" * 80)
    for rec in list_recipes():
        defaults = rec.get("defaults", {})
        source = str(defaults.get("SOURCE") or "")
        print(f"{rec['name']:<18}{rec.get('family', ''):<16}"
              f"{rec.get('title', '')}")
        if source:
            print(f"{'':<18}{'':<16}来源: {source}")
    print("\n用法: ./magnetar init --recipe <名称>")
    return 0


def main(argv: list[str] | None = None, project_root: Path | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    project_root = project_root or Path.cwd()
    cmd, rest = argv[0], argv[1:]
    if cmd == "init":
        return cmd_init(rest, project_root)
    if cmd in ("run", "dry-run"):
        if cmd == "dry-run" and "--dry-run" not in rest:
            rest = rest + ["--dry-run"]
        return cmd_run(rest, project_root)
    if cmd in ("list-recipes", "recipes"):
        return cmd_list_recipes(rest, project_root)
    print(f"未知命令: {cmd}\n{__doc__}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
