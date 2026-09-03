#!/bin/bash
# 安装/更新 Pulsar2 独立包（强制非 Docker）。
#
# 默认自动从 ModelScope（优先）/ HuggingFace(hf-mirror) 的 AXERA-TECH/Pulsar2
# 仓库获取**最新发布版**带 `_package.tar.gz` 的独立安装包（lite/full 变体），
# 下载并解压到 ~/.cache/magnetar/pulsar2/<版本>/ —— 解压后即为完整运行环境。
#
# 用法:
#   ./scripts/install_pulsar2.sh
#   PULSAR2_VERSION=7.0-patch1 PULSAR2_PACKAGE=full ./scripts/install_pulsar2.sh
#   PULSAR2_URL=https://.../ax_pulsar2_7.0_package.tar.gz ./scripts/install_pulsar2.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

cd "$REPO_ROOT"
exec python3 -m magnetar.pulsar2_util install "$@"
