#!/usr/bin/env bash
# 知策 · 江西省智能帮扶工作台 —— Linux 一键启动脚本
# 对应 Windows 版 一键启动.cmd + start_dev.ps1
# 架构：PostgreSQL 容器底座 + 本机 FastAPI 后端(8010) + 本机 Vue/Vite 前端(5173)
# 用法：
#   ./一键启动.sh              启动（默认自动打开浏览器，如系统支持）
#   ./一键启动.sh --no-open    仅启动，不打开浏览器（服务器/无桌面环境推荐）
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="$ROOT_DIR/deploy/docker-compose.yml"
ENV_FILE="$ROOT_DIR/deploy/.env"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"
STORAGE_DIR="$BACKEND_DIR/storage"
PID_FILE="$STORAGE_DIR/.aid_match_pids.json"
BACKEND_LOG="$STORAGE_DIR/backend.log"
FRONTEND_LOG="$STORAGE_DIR/frontend.log"
API_PORT=8010
FRONT_PORT=5173
NO_OPEN=0
[ "${1:-}" = "--no-open" ] && NO_OPEN=1

cd "$ROOT_DIR" || exit 1
mkdir -p "$STORAGE_DIR"

info()  { echo -e "$*"; }
ok()    { echo -e "\033[32m$*\033[0m"; }      # 绿
warn()  { echo -e "\033[33m$*\033[0m"; }      # 黄
err()   { echo -e "\033[31m$*\033[0m" >&2; }  # 红

echo ""
echo "============================================================"
ok  "  知策 · 江西省智能帮扶系统  |  一键启动"
echo "============================================================"
info "正在检查并启动服务，请稍候..."

# ---------- 1. 依赖检测 ----------
command -v docker >/dev/null 2>&1 || { err "错误：未检测到 docker，请先安装 Docker Engine。"; exit 1; }
docker compose version >/dev/null 2>&1 || { err "错误：未检测到 docker compose 插件。"; exit 1; }
command -v npm >/dev/null 2>&1 || { err "错误：未检测到 Node.js / npm，请先安装 Node.js 20+。"; exit 1; }

# 选择 Python：优先 .venv / backend/.venv，其次传入的环境变量，最后 PATH 中能 import 关键包的 python
resolve_python() {
  local candidates=() py
  [ -n "${AID_MATCH_PYTHON:-}" ] && candidates+=("$AID_MATCH_PYTHON")
  [ -x "$ROOT_DIR/.venv/bin/python" ] && candidates+=("$ROOT_DIR/.venv/bin/python")
  [ -x "$BACKEND_DIR/.venv/bin/python" ] && candidates+=("$BACKEND_DIR/.venv/bin/python")
  for py in python3 python; do command -v "$py" >/dev/null 2>&1 && candidates+=("$(command -v "$py")"); done
  local seen=" "
  for py in "${candidates[@]}"; do
    case "$seen" in *" $py "*) continue;; esac
    seen="$seen$py "
    "$py" -c "import fastapi, uvicorn, sqlalchemy, asyncpg" >/dev/null 2>&1 && { echo "$py"; return 0; }
  done
  return 1
}
PYTHON_BIN="$(resolve_python || true)"
if [ -z "$PYTHON_BIN" ]; then
  err "错误：未找到已安装 fastapi / uvicorn / sqlalchemy / asyncpg 的 Python 环境。"
  info "请先执行：cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  info "或设置 AID_MATCH_PYTHON=/path/to/python 指定解释器。"
  exit 1
fi

# docker daemon 检测
if ! docker info >/dev/null 2>&1; then
  err "错误：无法连接 Docker daemon，请先启动 Docker 服务（systemctl start docker）。"
  exit 1
fi

# ---------- 2. 启动 PostgreSQL 容器 ----------
info "[1/3] 启动并检查 PostgreSQL 数据库容器 (aid_match_postgres)..."
if [ -f "$ENV_FILE" ]; then
  docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d --wait --wait-timeout 90 postgres
else
  warn "  未找到 deploy/.env，使用默认配置（生产环境建议 cp deploy/.env.example deploy/.env 后修改密码）。"
  docker compose -f "$COMPOSE_FILE" up -d --wait --wait-timeout 90 postgres
fi
if [ $? -ne 0 ]; then err "错误：PostgreSQL 容器启动失败，请检查 Docker 状态与 compose 配置。"; exit 1; fi

# ---------- 3. 端口/进程工具函数 ----------
port_listening() {
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -tln 2>/dev/null | grep -q ":${port} "
  elif command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1
  else
    return 1
  fi
}

record_pids() {
  python3 - "$PID_FILE" "$1" "$2" <<'PY'
import json, sys
path, backend, frontend = sys.argv[1], sys.argv[2], sys.argv[3]
data = {}
try:
    data = json.load(open(path, encoding="utf-8"))
except Exception:
    pass
if backend:  data["backend_pid"] = int(backend)
if frontend: data["frontend_pid"] = int(frontend)
json.dump(data, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY
}

BACKEND_PID=""
FRONTEND_PID=""

# ---------- 4. 启动本机后端 ----------
if port_listening "$API_PORT"; then
  info "[2/3] 本机后端已在端口 $API_PORT 运行，跳过重复启动。"
else
  info "[2/3] 启动本机 FastAPI 后端 (端口 $API_PORT, Python: $PYTHON_BIN)..."
  # 用 setsid 独立会话启动，避免脚本所在终端关闭时带走服务进程
  if command -v setsid >/dev/null 2>&1; then
    ( cd "$BACKEND_DIR" && setsid "$PYTHON_BIN" -X utf8 -m uvicorn app.main:app \
        --host 0.0.0.0 --port "$API_PORT" --reload > "$BACKEND_LOG" 2>&1 < /dev/null & echo $! > "$STORAGE_DIR/.backend.pid" )
  else
    ( cd "$BACKEND_DIR" && nohup "$PYTHON_BIN" -X utf8 -m uvicorn app.main:app \
        --host 0.0.0.0 --port "$API_PORT" --reload > "$BACKEND_LOG" 2>&1 < /dev/null & echo $! > "$STORAGE_DIR/.backend.pid" )
  fi
  sleep 1
  BACKEND_PID="$(cat "$STORAGE_DIR/.backend.pid" 2>/dev/null || true)"
fi

# ---------- 5. 启动本机前端 ----------
if port_listening "$FRONT_PORT"; then
  info "[3/3] 本机前端已在端口 $FRONT_PORT 运行，跳过重复启动。"
else
  info "[3/3] 启动本机 Vue3 前端工作台 (端口 $FRONT_PORT, Vite 热更新)..."
  if command -v setsid >/dev/null 2>&1; then
    ( cd "$FRONTEND_DIR" && setsid npm run dev > "$FRONTEND_LOG" 2>&1 < /dev/null & echo $! > "$STORAGE_DIR/.frontend.pid" )
  else
    ( cd "$FRONTEND_DIR" && nohup npm run dev > "$FRONTEND_LOG" 2>&1 < /dev/null & echo $! > "$STORAGE_DIR/.frontend.pid" )
  fi
  sleep 1
  FRONTEND_PID="$(cat "$STORAGE_DIR/.frontend.pid" 2>/dev/null || true)"
fi

record_pids "$BACKEND_PID" "$FRONTEND_PID"

# ---------- 6. 健康检查 ----------
info "正在等待前后端健康检查通过..."
http_ok() { curl -fsS --max-time 2 --noproxy '*' "$1" >/dev/null 2>&1; }
api_ready=0 front_ready=0
for _ in $(seq 1 40); do
  [ "$api_ready" -eq 0 ] && http_ok "http://127.0.0.1:${API_PORT}/health" && api_ready=1
  [ "$front_ready" -eq 0 ] && http_ok "http://127.0.0.1:${FRONT_PORT}/" && front_ready=1
  [ "$api_ready" -eq 1 ] && [ "$front_ready" -eq 1 ] && break
  sleep 1
done
if [ "$api_ready" -eq 0 ] || [ "$front_ready" -eq 0 ]; then
  err "错误：服务未能在预期时间内就绪 (API=$api_ready, 前端=$front_ready)。"
  info "后端日志：$BACKEND_LOG"; info "前端日志：$FRONTEND_LOG"
  exit 1
fi

# ---------- 7. 局域网 IP ----------
lan_ip=""
if command -v ip >/dev/null 2>&1; then
  lan_ip="$(ip -4 -o addr show scope global 2>/dev/null \
    | grep -Ev '\b(docker|veth|virbr|br-|lo|tun|tap|wg|flannel|cali)' \
    | awk '{print $4}' | cut -d/ -f1 \
    | grep -E '^(192\.168\.|10\.|172\.(1[6-9]|2[0-9]|3[01])\.)' | head -n1)"
fi
[ -z "$lan_ip" ] && lan_ip="$(hostname -I 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i ~ /^(192\.168\.|10\.|172\.)/) {print $i; exit}}')"

echo
ok "知策 · 智能帮扶系统已启动就绪（前后端代码保存即自动热生效）："
info "  本机工作台 : http://localhost:${FRONT_PORT}/"
info "  本机 API   : http://127.0.0.1:${API_PORT}/docs"
if [ -n "$lan_ip" ]; then
  info "  ------------------------------------------------------------"
  ok  "  局域网工作台（同事可用）: http://${lan_ip}:${FRONT_PORT}/"
  ok  "  局域网 API 文档        : http://${lan_ip}:${API_PORT}/docs"
  info "  ------------------------------------------------------------"
fi
warn "提示：如需关闭系统请运行 ./一键关闭.sh；日志目录 backend/storage/。"
info "后端日志: $BACKEND_LOG"
info "前端日志: $FRONTEND_LOG"

# ---------- 8. 自动打开默认浏览器 ----------
URL="http://localhost:${FRONT_PORT}/"
if [ "$NO_OPEN" -eq 0 ]; then
  info "正在打开默认浏览器 → $URL"
  opened=0
  # xdg-open 会调用系统默认浏览器（含其已打开的会话），是首选方式
  if command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$URL" >/dev/null 2>&1 &
    opened=1
  else
    # 无 xdg-open 时按常见浏览器兜底
    for browser in google-chrome google-chrome-stable chromium chromium-browser firefox; do
      if command -v "$browser" >/dev/null 2>&1; then
        "$browser" "$URL" >/dev/null 2>&1 < /dev/null &
        opened=1
        break
      fi
    done
  fi
  if [ "$opened" -eq 1 ]; then
    ok "已请求默认浏览器打开工作台。若浏览器未自动弹出，请手动访问：$URL"
  else
    warn "未检测到可用浏览器，请手动在浏览器打开：$URL"
  fi
fi
exit 0
