# TOOLCHAIN（yaml step id: toolchain）

- kind: agent；skill: `.codex/skills/magnetar/hidden/toolchain/SKILL.md`
- depends_on: `stage_review_export`
- inputs: PULSAR2_HOME / PULSAR2_VERSION / PULSAR2_PACKAGE / PULSAR2_SOURCE / TASK_DIR / TARGET_HARDWARE / NPU_MODE / CXX_BSP_URL / HF_ENDPOINT / GH_PROXY
- outputs: pulsar2_command / cxx_toolchain_file / ax_runtime_root
- timeout: 1800s；retry: 1 次（download_failed / pulsar2_fetch_failed）
- on_failure: ask_user（Pulsar2 / BSP 不可获取）
- 要点：Pulsar2 **只使用独立安装包（强制不用 Docker）**：`PULSAR2_HOME` 或
  `~/.cache/magnetar/pulsar2/<版本>/` 未命中时，自动从 ModelScope（优先）/
  HF（hf-mirror 兜底）的 `AXERA-TECH/Pulsar2` 获取 **8.0**
  `*_package.tar.gz` 并解压（`PULSAR2_VERSION` 固定版本，默认 8.0、
  `PULSAR2_PACKAGE=lite|full` 选变体）；BSP/runtime 下载地址按芯片从 ax-pipeline
  `scripts/build_common.sh` 解析（`MSP_URL_DEFAULT` / `TOOLCHAIN_URL_DEFAULT`，
  `CXX_BSP_URL`/`CXX_TOOLCHAIN_URL` 可覆盖）
- BSP 公共目录：`magnetar.bsp_util.ensure_bsp(target_hw, cfg)` 自动下载/解压
  BSP 到 `MAGNETAR_BSP_HOME`（默认 `~/.cache/magnetar/bsp`），探测
  `AX_RUNTIME_ROOT`（include/ax_engine_api.h + lib/libax_engine.*）与
  aarch64 交叉编译器，路径固化进 TASK_DIR/config.json
  （`BSP_ROOT` / `AX_RUNTIME_ROOT` / `CXX_TOOLCHAIN`）；AX630C / AX620Q（AX620E
  NPU）的 runtime 与编译器默认同样来自 build_common.sh（ax630c：Arm GNU 9.2
  aarch64；ax620q：ax620q_bsp_sdk uclibc），下载失败才降级 C++
- LLM 分支：额外确认 `pulsar2 llm_build2 -h` 可用（Pulsar2 ≥ 6.0，不可用则
  blocked/提示升级独立包）；准备 ax-llm-build 工具（`ensure_axllm_build_tools`，
  默认经 GH_PROXY 克隆 `https://github.com/AXERA-TECH/ax-llm-build.git` 到 cache/）
- 后置：`pulsar2_available` gate → COMPILE（BSP 缺失仅降级 C++，不阻塞）
- AX8860：Pulsar2 ≥ 8.0；ax-pipeline 有对应 BSP 才准备 C++ runtime，否则记录降级。
