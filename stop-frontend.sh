#!/usr/bin/env bash
# tickflow-stock-panel — 停止前端 (dev-frontend.sh / dev.sh 的逆操作)
#
# 用法:
#   ./stop-frontend.sh                    # 停止 FRONTEND_PORT(默认 3011)上的 vite dev server
#   FRONTEND_PORT=5173 ./stop-frontend.sh # 指定端口
#
# 沿端口监听者向上追溯 pnpm dev 根, 整树结束 (连带 esbuild 等子进程)。
# 注意: 若前端是由 dev.sh 一并拉起的, dev.sh 检测到子进程退出会整体关闭,
#       后端也会随之停止 —— 这是 dev.sh「任一端退出即整体退出」的既有语义。

set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/dev-lib.sh"

FRONTEND_PORT="${FRONTEND_PORT:-3011}"

stop_repo_frontend "$FRONTEND_PORT"
