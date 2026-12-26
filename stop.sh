#!/usr/bin/env bash
# tickflow-stock-panel — 停止前后端 (dev.sh 的逆操作)
#
# 用法:
#   ./stop.sh                                # 停止 backend:3018 + frontend:3011
#   BACKEND_PORT=8000 FRONTEND_PORT=5173 ./stop.sh
#
# 等价于先后执行 stop-backend.sh 和 stop-frontend.sh。

set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/dev-lib.sh"

ENV_HOST="$(read_dotenv_value HOST)"
ENV_PORT="$(read_dotenv_value PORT)"
BACKEND_PORT="${BACKEND_PORT:-${PORT:-${ENV_PORT:-3018}}}"
FRONTEND_PORT="${FRONTEND_PORT:-3011}"

stop_repo_backend "$BACKEND_PORT"
echo
stop_repo_frontend "$FRONTEND_PORT"
