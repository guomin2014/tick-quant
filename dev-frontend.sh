#!/usr/bin/env bash
# tickflow-stock-panel — 仅启动前端
#
# 用法:
#   ./dev-frontend.sh                     # 默认 frontend:3011, 代理 backend:3018
#   FRONTEND_PORT=5173 ./dev-frontend.sh  # 改前端端口
#   BACKEND_PORT=8000 ./dev-frontend.sh   # 改代理目标端口(需后端已在该端口运行)

set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/dev-lib.sh"

ENV_HOST="$(read_dotenv_value HOST)"
ENV_PORT="$(read_dotenv_value PORT)"
BACKEND_HOST="${HOST:-${ENV_HOST:-0.0.0.0}}"
BACKEND_PORT="${BACKEND_PORT:-${PORT:-${ENV_PORT:-3018}}}"
FRONTEND_PORT="${FRONTEND_PORT:-3011}"
DISPLAY_HOST="$BACKEND_HOST"
if [[ "$DISPLAY_HOST" == "0.0.0.0" || "$DISPLAY_HOST" == "::" ]]; then
  DISPLAY_HOST="localhost"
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

require_cmd pnpm "npm i -g pnpm   或   corepack enable && corepack prepare pnpm@9 --activate"

# ===== 2. 端口占用检查 —— 占用就直接 kill =====
free_port frontend "$FRONTEND_PORT"

# ===== 3. 依赖安装 =====
# 前端依赖变化时重新安装 node_modules。
FRONTEND_MODULES="$FRONTEND_DIR/node_modules"
FRONTEND_DEPS_STAMP="$FRONTEND_MODULES/.tsp-deps-stamp"
frontend_sync_reason=""
if [ ! -d "$FRONTEND_MODULES" ]; then
  frontend_sync_reason="前端首次启动 — 安装 Node 依赖..."
elif deps_stale "$FRONTEND_DEPS_STAMP" "" "$FRONTEND_DIR/package.json" "$FRONTEND_DIR/pnpm-lock.yaml"; then
  frontend_sync_reason="前端 package.json / pnpm-lock.yaml 自上次安装后有变化 (git pull?) — 重新安装 Node 依赖..."
fi
if [ -n "$frontend_sync_reason" ]; then
  info "$frontend_sync_reason"
  ( cd "$FRONTEND_DIR" && pnpm install --frozen-lockfile )
  deps_fingerprint "" "$FRONTEND_DIR/package.json" "$FRONTEND_DIR/pnpm-lock.yaml" > "$FRONTEND_DEPS_STAMP" 2>/dev/null || true
  ok "前端依赖装好了"
fi

# ===== 4. 启动 + 日志前缀 =====
trap cleanup INT TERM

echo
echo -e "${BLUE}╭──────────────────────────────────────────────╮${NC}"
echo -e "${BLUE}│${NC}  ${GREEN}tickflow-stock-panel${NC}   ${GRAY}(frontend only)${NC}     ${BLUE}│${NC}"
echo -e "${BLUE}│${NC}                                              ${BLUE}│${NC}"
echo -e "${BLUE}│${NC}  frontend  ${YELLOW}http://$DISPLAY_HOST:$FRONTEND_PORT${NC}          ${BLUE}│${NC}"
echo -e "${BLUE}│${NC}  api proxy ${YELLOW}http://$BACKEND_HOST:$BACKEND_PORT${NC}          ${BLUE}│${NC}"
echo -e "${BLUE}│${NC}                                              ${BLUE}│${NC}"
echo -e "${BLUE}│${NC}  Ctrl-C 关闭前端                                ${BLUE}│${NC}"
echo -e "${BLUE}╰──────────────────────────────────────────────╯${NC}"
echo

(
  cd "$FRONTEND_DIR"
  BACKEND_HOST="$BACKEND_HOST" BACKEND_PORT="$BACKEND_PORT" \
    pnpm dev --host "$BACKEND_HOST" --port "$FRONTEND_PORT" 2>&1 \
    | prefix_awk "$(printf "${GREEN}[frontend]${NC} ")"
) &
PIDS+=("$!")

# 等 vite 退出
wait
