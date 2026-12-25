#!/usr/bin/env bash
# tickflow-stock-panel — 仅启动后端
#
# 用法:
#   ./dev-backend.sh                    # 默认 0.0.0.0:3018
#   BACKEND_PORT=8000 ./dev-backend.sh  # 改端口
#
# 前端代理仍走 dev.sh 或 dev-frontend.sh。

set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/dev-lib.sh"

ENV_HOST="$(read_dotenv_value HOST)"
ENV_PORT="$(read_dotenv_value PORT)"
BACKEND_HOST="${HOST:-${ENV_HOST:-0.0.0.0}}"
# Keep BACKEND_PORT as a backwards-compatible explicit override.
BACKEND_PORT="${BACKEND_PORT:-${PORT:-${ENV_PORT:-3018}}}"
UVICORN_ENV_ARGS=()
if [[ -f "$LIB_ROOT/.env" ]]; then
  UVICORN_ENV_ARGS=(--env-file "$LIB_ROOT/.env")
fi
DISPLAY_HOST="$BACKEND_HOST"
if [[ "$DISPLAY_HOST" == "0.0.0.0" || "$DISPLAY_HOST" == "::" ]]; then
  DISPLAY_HOST="localhost"
fi

# Match Docker's BACKEND_EXTRAS behavior so old CPUs can select Polars'
# rtcompat runtime before the backend starts. An exported value wins over .env.
if [[ -z "${BACKEND_EXTRAS+x}" && -f "$LIB_ROOT/.env" ]]; then
  BACKEND_EXTRAS="$(read_dotenv_value BACKEND_EXTRAS)"
fi
BACKEND_EXTRAS="${BACKEND_EXTRAS:-}"
backend_extras=()
if [[ -n "$BACKEND_EXTRAS" ]]; then
  read -r -a backend_extras <<< "$BACKEND_EXTRAS"
fi

# ===== 1. 依赖检查 =====
require_cmd() {
  local cmd="$1" hint="$2"
  if ! command -v "$cmd" >/dev/null 2>&1; then
    err "$cmd 未安装"
    echo "       安装方式:$hint"
    exit 1
  fi
}

require_cmd uv   "curl -LsSf https://astral.sh/uv/install.sh | sh"

# ===== 2. 端口占用检查 —— 占用就直接 kill =====
# 按本仓库 venv 的绝对路径识别整组后端进程。
# uvicorn --reload 的监听 socket 由 reloader 父进程创建并传给 server 子进程:
# 只 kill 监听者会让父进程立刻重生一个新子进程, 旧实例根本没退出 —— 每次重启
# 就多叠一套常驻 1GB+ 的后端。这里把父、子一起结束。
# 只处理同一端口的实例: 换端口再起一个 (如临时开 8000 调试) 不该被顺手杀掉。
kill_repo_backends() {
  local pattern="$BACKEND_DIR/(\.uv/)?\.venv/bin/python -m uvicorn app.main:app"
  local pids others=""
  pids=$(pgrep -f "$pattern" 2>/dev/null || true)
  if [ -z "$pids" ]; then
    return 0
  fi
  local to_kill=""
  local pid cmd
  for pid in $pids; do
    cmd=$(ps -o command= -p "$pid" 2>/dev/null || true)
    if [[ "$cmd" == *"--port $BACKEND_PORT"* ]]; then
      to_kill="$to_kill $pid"
    else
      others="$others $pid"
    fi
  done
  if [ -n "$others" ]; then
    warn "检测到其他端口上的本项目后端实例 (PID:$others), 未处理。"
    warn "如需一并结束: kill$others"
  fi
  if [ -z "$to_kill" ]; then
    return 0
  fi
  warn "结束本项目同端口后端实例 PID:$(echo "$to_kill" | xargs)"
  echo "$to_kill" | xargs kill 2>/dev/null || true
  sleep 1
  local left
  left=$(echo "$to_kill" | xargs -n1 sh -c 'kill -0 "$0" 2>/dev/null && echo "$0"' || true)
  if [ -n "$left" ]; then
    echo "$left" | xargs kill -9 2>/dev/null || true
    sleep 1
  fi
  return 0
}

# 先按仓库路径结束整组后端, 再查端口:
# 反过来的话 free_port 会先杀掉监听者 (reload 的子进程), 父进程随即重生一个,
# 端口检查看到的又是新进程。
kill_repo_backends
free_port backend "$BACKEND_PORT"

# ===== 3. 依赖安装 =====
# 先在项目环境之外选出可用的解释器，避免 uv 在检查旧环境之前重建它。
# macOS 自带的 Bash 3.2 在 set -u 下需要保护空数组展开。
backend_env="$(
  cd "$BACKEND_DIR"
  uv run --no-project --no-config --python 'cpython>=3.11,<3.15' \
    python -I "$LIB_ROOT/scripts/dev_backend.py" ${backend_extras[@]+"${backend_extras[@]}"}
)" || { err "后端环境准备失败，请检查 uv 和 CPython 3.11 至 3.14 的安装。"; exit 1; }
BACKEND_VENV="$BACKEND_DIR/$backend_env"

# ===== 4. 启动 + 日志前缀 =====
trap cleanup INT TERM

echo
echo -e "${BLUE}╭──────────────────────────────────────────────╮${NC}"
echo -e "${BLUE}│${NC}  ${GREEN}tickflow-stock-panel${NC}   ${GRAY}(backend only)${NC}      ${BLUE}│${NC}"
echo -e "${BLUE}│${NC}                                              ${BLUE}│${NC}"
echo -e "${BLUE}│${NC}  backend   ${YELLOW}http://$DISPLAY_HOST:$BACKEND_PORT${NC}          ${BLUE}│${NC}"
echo -e "${BLUE}│${NC}                                              ${BLUE}│${NC}"
echo -e "${BLUE}│${NC}  Ctrl-C 关闭后端                                ${BLUE}│${NC}"
echo -e "${BLUE}╰──────────────────────────────────────────────╯${NC}"
echo

(
  cd "$BACKEND_DIR"
  export VIRTUAL_ENV="$BACKEND_VENV" PATH="$BACKEND_VENV/bin:$PATH"
  "$BACKEND_VENV/bin/python" -m uvicorn app.main:app ${UVICORN_ENV_ARGS[@]+"${UVICORN_ENV_ARGS[@]}"} --reload \
    --host "$BACKEND_HOST" --port "$BACKEND_PORT" 2>&1 \
    | prefix_awk "$(printf "${BLUE}[backend ]${NC} ")"
) &
PIDS+=("$!")

# 等 uvicorn 退出
wait
