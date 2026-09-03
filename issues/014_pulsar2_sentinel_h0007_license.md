# Pulsar2 Sentinel H0007 授权错误自愈（客户高频反馈）

## 现象

客户运行 Pulsar2（独立包 `*_package.tar.gz`，非 Docker）编译时频繁报：

```text
Sentinel LDK Protection System: Sentinel key not found (H0007)
```

## 根因

1. 官方 `bin/pulsar2` 启动器只在
   `$HOME/.hasplm/installed/32434/Unlocked_20230901_perpetual.v2c` **不存在时**才拷贝；
   同名但内容错误/过期的 v2c（旧包、测试残留、复制损坏）不会被替换 → Sentinel 拒绝加载；
2. 失败后 `~/.hasplm/fs/32434/` 卷状态损坏且 `error_32434.log` 残留，
   即使之后补了正确 v2c 仍可能继续 H0007；
3. HOME 不可写/服务化运行时，license 落在错误目录，官方启动器也没有设置
   `HASP_HOME`。

## 修复（已合入 magnetar/pulsar2_util.py）

- `_ensure_package_license()`：v2c 缺失、内容不同（sha256 对比）或
  `error_32434.log` 存在时，先清 `fs/32434` 与错误日志，再重写 v2c，
  并记录 `.magnetar-license.json`；
- `package_env()` 显式设置 `HASP_HOME`（默认 `$HOME/.hasplm`，可自定义）；
- `run_pulsar2()` 检测到 `H0007/Sentinel` 时自动修复 license 并重试一次；
- `./magnetar check`（`pulsar2_util status`）作为自检入口：
  直接重装/修复并打印 v2c sha256。

## 客户侧排查步骤

```bash
./magnetar check                 # 自动修复并显示 License: OK
# 仍失败：
export HASP_HOME=$HOME/.hasplm   # 或其它可写目录
./scripts/install_pulsar2.sh --force
python -m magnetar.pulsar2_util status
```

最终手段：删除 `$HASP_HOME`（默认 `~/.hasplm`）后重新运行一次编译，让工具重建授权状态。

## 验证

- 单测：v2c 内容变化即覆盖、HASP_HOME 隔离；
- 真实环境：故意写入损坏 v2c + `error_32434.log` 后，`status` 自动恢复为包内 v2c，
  YOLOv8n 重新 COMPILE 通过，无 H0007。
