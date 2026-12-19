#!/bin/bash
# 手动启动 LocalAgent（launchd 托管）
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
plist="$HOME/Library/LaunchAgents/com.huayang.localagent.plist"
service="gui/$(id -u)/com.huayang.localagent"

if [[ ! -f "$plist" || ! -x "$project_dir/.venv/bin/python" ]]; then
  echo "LocalAgent 尚未安装完整，请先按 README.md 配置虚拟环境和 LaunchAgent。" >&2
  exit 1
fi

mkdir -p "$project_dir/workspace/logs"
if ! launchctl print "$service" >/dev/null 2>&1; then
  launchctl bootstrap "gui/$(id -u)" "$plist"
fi
# 不带 -k：已运行的后台保持运行，已加载但停止的后台会启动。
launchctl kickstart "$service"

# load/bootstrap 不会恢复已退出的 GUI 子进程，需单独补启。
cd "$project_dir"
LOCALAGENT_WORKSPACE="$project_dir/workspace" \
  "$project_dir/.venv/bin/python" -m localagent.gui ensure
echo "LocalAgent 已启动（launchd 托管）。管理页面：http://127.0.0.1:8765"
