#!/usr/bin/env bash
# dev-lib.sh — dev-backend.sh / dev-frontend.sh 共用的辅助函数
# 仅供 source,不要直接执行。

set -euo pipefail

LIB_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$LIB_ROOT/backend"
FRONTEND_DIR="$LIB_ROOT/frontend"

# Read only the launcher-owned keys from .env. Do not source the whole file:
# .env is data, not a shell script, and may contain values that are unsafe or
# invalid as Bash syntax. Exported environment variables keep highest priority.
read_dotenv_value() {
  local key="$1"
  if [[ ! -f "$LIB_ROOT/.env" ]]; then
    return 0
  fi
  awk -v wanted="$key" '
    $0 ~ "^[[:space:]]*" wanted "[[:space:]]*=" {
      sub(/^[^=]*=/, "")
      sub(/[[:space:]]+#.*$/, "")
      gsub(/^[[:space:]]+|[[:space:]]+$/, "")
      if (($0 ~ /^".*"$/) || ($0 ~ /^\047.*\047$/)) {
        $0 = substr($0, 2, length($0) - 2)
      }
      print
      exit
    }
  ' "$LIB_ROOT/.env"
}

BLUE='\033[0;34m'
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[0;33m'
GRAY='\033[0;90m'
NC='\033[0m'

info()  { echo -e "${GRAY}[dev]${NC} $*"; }
ok()    { echo -e "${GREEN}[dev]${NC} $*"; }
warn()  { echo -e "${YELLOW}[dev]${NC} $*"; }
err()   { echo -e "${RED}[dev]${NC} $*" >&2; }

# 用 awk 加前缀(macOS sed 没有 -u line-buffered,改用 awk + fflush 兼容)
prefix_awk() {
  awk -v p="$1" '{ print p $0; fflush() }'
}

# ===== 端口占用检查 —— 占用就直接 kill =====
free_port() {
  local name="$1" port="$2"
  local pids
  pids=$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
  if [ -z "$pids" ]; then
    return 0
  fi
  warn "端口 $port($name)被占用,kill 现有进程 PID: $(echo "$pids" | xargs)"
  # 先 TERM
  echo "$pids" | xargs kill 2>/dev/null || true
  sleep 1
  # 还活着就 KILL
  pids=$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
  if [ -n "$pids" ]; then
    warn "TERM 没杀掉,改用 KILL -9"
    echo "$pids" | xargs kill -9 2>/dev/null || true
    sleep 1
  fi
  # 再确认一次
  pids=$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
  if [ -n "$pids" ]; then
    err "端口 $port 仍被占用 — kill 失败。请手动处理:lsof -i :$port"
    exit 1
  fi
  ok "端口 $port 已释放"
}

# ===== 依赖指纹(macOS 没有 sha256sum,用 shasum 兼容) =====
if command -v sha256sum >/dev/null 2>&1; then
  SHA256_CMD=(sha256sum)
else
  SHA256_CMD=(shasum -a 256)  # macOS 默认只有 shasum
fi
deps_fingerprint() {
  local label="$1"; shift
  local f
  {
    echo "label:$label"
    for f in "$@"; do
      if [ -f "$f" ]; then cat "$f"; else echo "missing:$f"; fi
    done
  } | "${SHA256_CMD[@]}" | cut -d' ' -f1
}
deps_stale() {
  local stamp="$1" label="$2"; shift 2
  [ "$(deps_fingerprint "$label" "$@")" != "$(cat "$stamp" 2>/dev/null || true)" ]
}

# ===== 日志前缀启动(CTRL-C 杀子进程树,防止孤儿) =====
PIDS=()

# 结束整棵子树: 只 kill 子 shell 自己会把 uvicorn/vite 留在原地变成孤儿
# (实测存在存活数天的残留 vite)。递归先杀后代再杀父进程。
kill_tree() {
  local pid="$1" child
  for child in $(pgrep -P "$pid" 2>/dev/null || true); do
    kill_tree "$child"
  done
  kill "$pid" 2>/dev/null || true
}

cleanup() {
  echo
  info "关闭服务..."
  for pid in "${PIDS[@]:-}"; do
    if [ -n "$pid" ]; then
      kill_tree "$pid"
    fi
  done
  # 等子进程退出,避免孤儿
  wait 2>/dev/null || true
  ok "已退出"
  exit 0
}

# ===== 停止服务(stop-*.sh 用) =====

# 递归列出 pid 的全部子孙进程(不含自身)
child_pids() {
  local pid="$1" child
  for child in $(pgrep -P "$pid" 2>/dev/null || true); do
    child_pids "$child"
    echo "$child"
  done
}

# 结束整棵进程树: 先统一收集成员再 TERM, 宽限后 KILL 幸存者。
# 与 kill_tree 的区别: kill_tree 只发 TERM 且用于本脚本自己的子进程;
# 这里面对的是非子进程, 需要兜底 KILL。
stop_pid_tree() {
  local root="$1"
  local members p left=""
  members="$(child_pids "$root"; echo "$root")"
  members="$(printf '%s\n' $members | sort -un | tr '\n' ' ')"
  [ -z "${members// /}" ] && return 0
  # shellcheck disable=SC2086
  kill $members 2>/dev/null || true
  sleep 1
  for p in $members; do
    kill -0 "$p" 2>/dev/null && left="$left $p"
  done
  if [ -n "$left" ]; then
    # shellcheck disable=SC2086
    kill -9 $left 2>/dev/null || true
    sleep 1
  fi
}

# 进程工作目录 (lsof -d cwd)
pid_cwd() {
  lsof -a -p "$1" -d cwd -Fn 2>/dev/null | awk '/^n/{sub(/^n/, ""); print; exit}'
}

# 从 pid 沿 PPID 向上找服务根: 命令行匹配 regex 且工作目录在 required_cwd
# 内的最顶层祖先 (如 vite → pnpm exe → pnpm dev)。找不到匹配时返回 pid 本身。
# cwd 约束防止误把「通过 pnpm/uvicorn 启动的无关进程」算进本项目。
service_root_pid() {
  local pid="$1" regex="$2" required_cwd="$3"
  local best="$1" ppid cmd cwd
  for _ in 1 2 3 4 5 6 7 8; do
    ppid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d '[:space:]')
    [[ "$ppid" =~ ^[0-9]+$ ]] || break
    [ "$ppid" -le 1 ] && break
    cmd=$(ps -o command= -p "$ppid" 2>/dev/null || true)
    [[ "$cmd" =~ $regex ]] || break
    if [ -n "$required_cwd" ]; then
      cwd=$(pid_cwd "$ppid")
      [ "$cwd" = "$required_cwd" ] || break
    fi
    best="$ppid"
    pid="$ppid"
  done
  printf '%s\n' "$best"
}

port_listeners() {
  lsof -nP -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null || true
}

# 停止后端: 端口监听者向上追溯到 uvicorn 根再整树结束。
# uvicorn --reload 的监听 socket 在 spawn 子进程上, 只杀监听者会被 reloader
# 立刻重生 —— 必须杀掉 reloader 父进程所在的整棵树。
stop_repo_backend() {
  local port="$1"
  local pid root cmd cwd others=""
  local roots=""

  # 1) 端口监听者 → 服务根 (覆盖 --reload 父子结构)
  for pid in $(port_listeners "$port"); do
    root=$(service_root_pid "$pid" 'uvicorn|app\.main:app' "$BACKEND_DIR")
    cmd=$(ps -o command= -p "$root" 2>/dev/null || true)
    cwd=$(pid_cwd "$root")
    if [[ "$cmd" == *uvicorn* || "$cmd" == *app.main* ]] && \
       { [ "$cwd" = "$BACKEND_DIR" ] || [[ "$cmd" == *"$BACKEND_DIR"* ]]; }; then
      roots="$roots $root"
    else
      warn "端口 $port 的监听进程 (PID $pid) 不是本项目后端, 未处理"
    fi
  done

  # 2) 补扫: 同端口但没占监听的本仓库后端 (异常启动形态)
  for pid in $(pgrep -f "app\.main:app" 2>/dev/null || true); do
    cmd=$(ps -o command= -p "$pid" 2>/dev/null || true)
    case "$cmd" in *uvicorn*) ;; *) continue ;; esac
    cwd=$(pid_cwd "$pid")
    [ "$cwd" = "$BACKEND_DIR" ] || continue
    case "$cmd" in
      *"port $port"*|*"port=$port"*|*" -p $port"*|*" -p$port"*) roots="$roots $pid" ;;
      *) others="$others $pid" ;;
    esac
  done

  # 去重
  roots=$(printf '%s\n' $roots | sort -un | tr '\n' ' ')
  if [ -z "${roots// /}" ]; then
    ok "后端未在运行 (端口 $port 无监听)"
  else
    info "停止后端实例 PID:$(echo "$roots" | xargs)"
    for pid in $roots; do
      stop_pid_tree "$pid"
    done
    local left
    left=$(port_listeners "$port")
    if [ -z "$left" ]; then
      ok "后端已停止"
    else
      warn "端口 $port 仍被占用 PID:$(echo "$left" | xargs), 请手动检查:lsof -i :$port"
    fi
  fi

  if [ -n "$others" ]; then
    warn "检测到其他端口上的本项目后端实例 (PID:$others), 未处理。"
    warn "如需一并结束: kill$others"
  fi
}

# 停止前端: 端口监听者 (vite node) 向上追溯到 pnpm dev 根再整树结束,
# 连带 esbuild 等子进程。
stop_repo_frontend() {
  local port="$1"
  local pid root cmd
  local roots=""

  for pid in $(port_listeners "$port"); do
    root=$(service_root_pid "$pid" 'pnpm|vite' "$FRONTEND_DIR")
    cmd=$(ps -o command= -p "$root" 2>/dev/null || true)
    if [[ "$cmd" == *pnpm* || "$cmd" == *vite* || "$cmd" == *node* ]]; then
      roots="$roots $root"
    else
      warn "端口 $port 的监听进程 (PID $pid) 不是本项目前端 dev server, 未处理"
    fi
  done

  roots=$(printf '%s\n' $roots | sort -un | tr '\n' ' ')
  if [ -z "${roots// /}" ]; then
    ok "前端未在运行 (端口 $port 无监听)"
    return 0
  fi

  info "停止前端实例 PID:$(echo "$roots" | xargs)"
  for pid in $roots; do
    stop_pid_tree "$pid"
  done
  local left
  left=$(port_listeners "$port")
  if [ -z "$left" ]; then
    ok "前端已停止"
  else
    warn "端口 $port 仍被占用 PID:$(echo "$left" | xargs), 请手动检查:lsof -i :$port"
  fi
}
