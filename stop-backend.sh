#!/usr/bin/env bash
# tickflow-stock-panel — 停止后端 (dev-backend.sh / dev.sh 的逆操作)
#
# 用法:
#   ./stop-backend.sh                    # 停止 BACKEND_PORT(默认 3018)上的本项目后端
#   BACKEND_PORT=8000 ./stop-backend.sh  # 指定端口
#
# 只结束本仓库 backend 目录启动的 uvicorn 进程 (含 --reload 父子整组);
# 其他端口的本项目实例只提示不处理, 非本项目进程一律不动。

set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/dev-lib.sh"

ENV_HOST="$(read_dotenv_value HOST)"
ENV_PORT="$(read_dotenv_value PORT)"
BACKEND_PORT="${BACKEND_PORT:-${PORT:-${ENV_PORT:-3018}}}"

stop_repo_backend "$BACKEND_PORT"
