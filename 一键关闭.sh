#!/usr/bin/env bash
# 一键关闭.sh —— Linux 版停止脚本（对应 Windows 的 一键关闭.cmd / stop_dev.ps1）
# 停止本机前后端进程与 PostgreSQL 容器，保留数据库卷、政策数据与日志。
# 用法：./一键关闭.sh
set -u

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="$ROOT_DIR/deploy/docker-compose.yml"
ENV_FILE="$ROOT_DIR/deploy/.env"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"
STORAGE_DIR="$BACKEND_DIR/storage"
PID_FILE="$STORAGE_DIR/.aid_match_pids.json"

echo "正在停止 知策 · 江西省智能帮扶系统..."

# ---------- 工具函数 ----------
is_pid_alive() { [ "$1" -gt 4 ] 2>/dev/null && kill -0 "$1" 2>/dev/null; }

# 临时文件收集所有候选 PID，避免嵌套进程替换在不同 shell 下的兼容问题
PID_TMP="$(mktemp 2>/dev/null || echo /tmp/.aid_match_pids_$$)"
: > "$PID_TMP" 2>/dev/null || true

# 收集本项目的相关 PID：来自记录文件 + 命令行匹配 + 端口占用
collect_pids() {
  local p v
  : > "$PID_TMP"

  # 1) 启动时记录的 PID
  if [ -f "$PID_FILE" ]; then
    python3 - "$PID_FILE" >> "$PID_TMP" <<'PY' 2>/dev/null
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    for k in ("backend_pid", "frontend_pid"):
        if d.get(k): print(int(d[k]))
except Exception:
    pass
PY
  fi
  for f in "$STORAGE_DIR/.backend.pid" "$STORAGE_DIR/.frontend.pid"; do
    [ -f "$f" ] && cat "$f" >> "$PID_TMP" 2>/dev/null
  done

  # 2) 命令行匹配本项目进程（uvicorn app.main:app / vite / npm run dev）
  if command -v pgrep >/dev/null 2>&1; then
    pgrep -f "uvicorn app.main:app" >> "$PID_TMP" 2>/dev/null || true
    # vite/npm：只保留属于本项目的进程
    for v in $(pgrep -f "vite|npm run dev" 2>/dev/null); do
      cmd="$(tr '\0' ' ' < /proc/$v/cmdline 2>/dev/null)"
      case "$cmd" in *"$FRONTEND_DIR"*|*"aid-match-frontend"*|*"vite"*) echo "$v" >> "$PID_TMP";; esac
    done
  fi

  # 3) 端口占用者（8010 / 5173）
  for port in 8010 5173; do
    if command -v ss >/dev/null 2>&1; then
      ss -ltnp 2>/dev/null | grep ":${port} " | grep -oE 'pid=[0-9]+' | cut -d= -f2 >> "$PID_TMP" 2>/dev/null || true
    elif command -v lsof >/dev/null 2>&1; then
      lsof -t -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null >> "$PID_TMP" || true
    fi
  done

  # 去重、过滤非法值
  sort -un "$PID_TMP" 2>/dev/null | grep -E '^[0-9]+$' || true
}

# 终止进程及其子进程（温和退出，超时后强制）
terminate_tree() {
  local root_pid="$1" child
  [ "$root_pid" -le 4 ] 2>/dev/null && return 0
  is_pid_alive "$root_pid" || return 0
  # 递归子进程
  for child in $(pgrep -P "$root_pid" 2>/dev/null); do terminate_tree "$child"; done
  kill -TERM "$root_pid" 2>/dev/null || true
}

# ---------- 1. 终止本机前后端 ----------
# 用临时文件承载 PID 列表，避免 mapfile + 进程替换在某些 shell 下的兼容问题
collect_pids > "$PID_TMP.list" 2>/dev/null || true
PIDS=()
while read -r p; do
  case "$p" in ''|*[!0-9]*) ;; *) PIDS+=("$p");; esac
done < "$PID_TMP.list"
if [ "${#PIDS[@]}" -gt 0 ]; then
  info_pids="$(printf '%s ' "${PIDS[@]}")"
  echo "  发现待停止进程 PID: $info_pids"
  for p in "${PIDS[@]}"; do terminate_tree "$p"; done
  # 等待退出，最多约 5 秒
  for _ in $(seq 1 10); do
    alive=0
    for p in "${PIDS[@]}"; do is_pid_alive "$p" && alive=1; done
    [ "$alive" -eq 0 ] && break
    sleep 0.5
  done
  for p in "${PIDS[@]}"; do
    if is_pid_alive "$p"; then echo "  强制终止残留进程 $p"; kill -KILL "$p" 2>/dev/null || true; fi
  done
fi

# 清理 PID 文件
rm -f "$PID_FILE" "$STORAGE_DIR/.backend.pid" "$STORAGE_DIR/.frontend.pid"

# ---------- 2. 停止 PostgreSQL 容器（保留数据卷）----------
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  echo "正在停止 PostgreSQL 容器 (保留数据库数据卷)..."
  if [ -f "$ENV_FILE" ]; then
    docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" stop postgres 2>/dev/null || true
  else
    docker compose -f "$COMPOSE_FILE" stop postgres 2>/dev/null || true
  fi
fi

# ---------- 3. 校验端口 ----------
remain=""
for port in 8010 5173; do
  if command -v ss >/dev/null 2>&1; then
    ss -tln 2>/dev/null | grep -q ":${port} " && remain="$remain $port"
  elif command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1 && remain="$remain $port"
  fi
done
rm -f "$PID_TMP" "$PID_TMP.list" 2>/dev/null || true
if [ -n "$remain" ]; then
  echo -e "\033[31m警告：端口${remain}仍有残留监听，请检查是否有其他程序占用。\033[0m" >&2
  exit 1
fi

echo -e "\033[32m本机前后端服务与 PostgreSQL 容器已全部停止，政策数据、数据库卷与日志已安全保留。\033[0m"
exit 0
