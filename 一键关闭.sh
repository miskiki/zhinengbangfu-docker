#!/usr/bin/env bash
# 一键关闭.sh —— Linux 版停止脚本（对应 Windows 的 一键关闭.cmd / stop_dev.ps1）
# 停止本机前后端进程与 PostgreSQL 容器，保留数据库卷、政策数据与日志。
# 用法：./一键关闭.sh
set -u

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
COMPOSE_FILE="$ROOT_DIR/deploy/docker-compose.yml"
ENV_FILE="$ROOT_DIR/deploy/.env"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"
STORAGE_DIR="$BACKEND_DIR/storage"
PID_FILE="$STORAGE_DIR/.aid_match_pids.json"
API_PORT=8010
FRONT_PORT=5173

BACKEND_REAL="$(cd "$BACKEND_DIR" 2>/dev/null && pwd -P || printf '%s' "$BACKEND_DIR")"
FRONTEND_REAL="$(cd "$FRONTEND_DIR" 2>/dev/null && pwd -P || printf '%s' "$FRONTEND_DIR")"

info() { echo -e "$*"; }
ok()   { echo -e "\033[32m$*\033[0m"; }
warn() { echo -e "\033[33m$*\033[0m"; }
err()  { echo -e "\033[31m$*\033[0m" >&2; }

echo "正在停止 知策 · 江西省智能帮扶系统..."

# ---------- 工具函数 ----------
# 合法 PID：正整数、非 1、非本脚本自身及父进程（不能再用 -gt 4：容器/PID 命名空间内服务 PID 可能很小）
pid_valid() {
  case "${1:-}" in ''|*[!0-9]*) return 1 ;; esac
  [ "$1" -gt 1 ] || return 1
  [ "$1" -ne "$$" ] || return 1
  [ "$1" -ne "${PPID:-0}" ] || return 1
  return 0
}

is_pid_alive() { pid_valid "${1:-}" && kill -0 "$1" 2>/dev/null; }

proc_cmdline() { tr '\0' ' ' < "/proc/$1/cmdline" 2>/dev/null; }
proc_cwd()     { readlink "/proc/$1/cwd" 2>/dev/null; }

# 判断 PID 是否属于本项目：返回 0=后端 1=前端 2=无关进程/已退出
# 必须校验 cwd，避免重启后 PID 复用或机器上其他项目的 uvicorn/vite 被误杀
proc_role() {
  local pid="$1" cmd cwd
  pid_valid "$pid" || return 2
  cmd="$(proc_cmdline "$pid")"
  [ -n "$cmd" ] || return 2          # 内核线程、僵尸进程 cmdline 为空
  cwd="$(proc_cwd "$pid")"
  if [ "$cwd" = "$BACKEND_REAL" ]; then
    case "$cmd" in
      *uvicorn*app.main:app*) return 0 ;;
    esac
  fi
  if [ "$cwd" = "$FRONTEND_REAL" ]; then
    case "$cmd" in
      *vite*|*npm*|*node*) return 1 ;;
    esac
  fi
  return 2
}

# 读取启动时记录的 PID（JSON + 两个纯文本文件），不做任何校验，仅作为候选
recorded_pids() {
  local f pid
  if [ -f "$PID_FILE" ]; then
    grep -oE '"(backend_pid|frontend_pid)"[[:space:]]*:[[:space:]]*[0-9]+' "$PID_FILE" 2>/dev/null \
      | grep -oE '[0-9]+$' || true
  fi
  for f in "$STORAGE_DIR/.backend.pid" "$STORAGE_DIR/.frontend.pid"; do
    [ -f "$f" ] || continue
    pid="$(tr -d '[:space:]' < "$f" 2>/dev/null || true)"
    case "$pid" in ''|*[!0-9]*) ;; *) printf '%s\n' "$pid" ;; esac
  done
}

port_pids() {
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -ltnp 2>/dev/null | grep -E ":${port}[[:space:]]" | grep -oE 'pid=[0-9]+' | cut -d= -f2 || true
  elif command -v lsof >/dev/null 2>&1; then
    lsof -t -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null || true
  fi
}

PID_TMP="$(mktemp 2>/dev/null || echo "/tmp/.aid_match_pids_$$")"
PID_TMP_CAND="$PID_TMP.candidates"
PID_TMP_SORTED="$PID_TMP.sorted"
cleanup_tmp() { rm -f "$PID_TMP" "$PID_TMP_CAND" "$PID_TMP_SORTED" 2>/dev/null || true; }
trap cleanup_tmp EXIT

# 收集本项目的相关 PID：记录文件 + 命令行 + 端口占用，全部经 proc_role 校验
collect_project_pids() {
  local pid role port
  : > "$PID_TMP_CAND"

  recorded_pids >> "$PID_TMP_CAND" 2>/dev/null || true
  if command -v pgrep >/dev/null 2>&1; then
    pgrep -f 'uvicorn.*app\.main:app' >> "$PID_TMP_CAND" 2>/dev/null || true
    pgrep -f 'vite|npm run dev' >> "$PID_TMP_CAND" 2>/dev/null || true
  fi
  for port in "$API_PORT" "$FRONT_PORT"; do
    port_pids "$port" >> "$PID_TMP_CAND" 2>/dev/null || true
  done

  sort -un "$PID_TMP_CAND" 2>/dev/null > "$PID_TMP_SORTED" || true
  while IFS= read -r pid; do
    case "$pid" in ''|*[!0-9]*) continue ;; esac
    proc_role "$pid"
    role=$?
    if [ "$role" -ne 2 ]; then
      printf '%s\n' "$pid"
    fi
  done < "$PID_TMP_SORTED"
}

# 终止进程及其子进程（温和退出，外层超时后强制）
terminate_tree() {
  local root_pid="$1" child
  pid_valid "$root_pid" || return 0
  kill -0 "$root_pid" 2>/dev/null || return 0
  for child in $(pgrep -P "$root_pid" 2>/dev/null); do terminate_tree "$child"; done
  kill -TERM "$root_pid" 2>/dev/null || true
}

# ---------- 1. 终止本机前后端 ----------
collect_project_pids > "$PID_TMP" 2>/dev/null || true
PIDS=()
while IFS= read -r p; do
  case "$p" in ''|*[!0-9]*) ;; *) PIDS+=("$p");; esac
done < "$PID_TMP"

if [ "${#PIDS[@]}" -gt 0 ]; then
  echo "  发现本项目待停止进程 PID: $(printf '%s ' "${PIDS[@]}")"
  for p in "${PIDS[@]}"; do terminate_tree "$p"; done
  # 等待退出，最多约 5 秒
  for _ in $(seq 1 10); do
    alive=0
    for p in "${PIDS[@]}"; do is_pid_alive "$p" && alive=1; done
    [ "$alive" -eq 0 ] && break
    sleep 0.5
  done
  for p in "${PIDS[@]}"; do
    if is_pid_alive "$p"; then
      echo "  强制终止残留进程 $p"
      kill -KILL "$p" 2>/dev/null || true
    fi
  done
else
  echo "  未发现本项目残留的前后端进程。"
fi

# 清理 PID 文件
rm -f "$PID_FILE" "$STORAGE_DIR/.backend.pid" "$STORAGE_DIR/.frontend.pid" 2>/dev/null || true

# ---------- 2. 停止 PostgreSQL 容器（保留数据卷）----------
docker_ready() {
  docker info >/dev/null 2>&1 && return 0
  if [ -z "${DOCKER_CONTEXT:-}" ] && DOCKER_CONTEXT=desktop-linux docker info >/dev/null 2>&1; then
    export DOCKER_CONTEXT=desktop-linux
    return 0
  fi
  return 1
}

docker_rc=0
docker_skipped=0
if ! command -v docker >/dev/null 2>&1; then
  docker_skipped=1
  warn "未检测到 docker 命令，跳过停止 PostgreSQL 容器。"
elif ! docker_ready; then
  docker_skipped=1
  info "Docker 服务当前未运行（Docker Desktop 未启动时 PostgreSQL 容器不会运行），跳过停止容器。"
else
  echo "正在停止 PostgreSQL 容器 (保留数据库数据卷)..."
  if [ -f "$ENV_FILE" ]; then
    docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" stop postgres || docker_rc=$?
  else
    docker compose -f "$COMPOSE_FILE" stop postgres || docker_rc=$?
  fi
  if [ "$docker_rc" -ne 0 ]; then
    err "警告：PostgreSQL 容器停止失败（docker compose 返回码 $docker_rc）。"
  fi
fi

# ---------- 3. 校验端口 ----------
remain=""
for port in "$API_PORT" "$FRONT_PORT"; do
  if command -v ss >/dev/null 2>&1; then
    ss -tln 2>/dev/null | grep -qE ":${port}[[:space:]]" && remain="$remain $port"
  elif command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1 && remain="$remain $port"
  fi
done

if [ -n "$remain" ] || [ "$docker_rc" -ne 0 ]; then
  if [ -n "$remain" ]; then
    err "警告：端口${remain} 仍有残留监听，请检查是否有其他程序占用。"
  fi
  if [ "$docker_rc" -ne 0 ]; then
    err "PostgreSQL 容器未能正常停止，请确认 Docker Desktop 状态后重试。"
  fi
  exit 1
fi

if [ "$docker_skipped" -eq 1 ]; then
  ok "本机前后端服务已全部停止（PostgreSQL 容器未运行，已跳过）；政策数据、数据库卷与日志已安全保留。"
else
  ok "本机前后端服务与 PostgreSQL 容器已全部停止，政策数据、数据库卷与日志已安全保留。"
fi
exit 0
