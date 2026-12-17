#!/usr/bin/env bash
# 知策 · 江西省智能帮扶工作台 —— Linux 一键启动脚本
# 对应 Windows 版 一键启动.cmd + start_dev.ps1
# 架构：PostgreSQL 容器底座 + 本机 FastAPI 后端(8010) + 本机 Vue/Vite 前端(5173)
# 用法：
#   ./一键启动.sh              启动（默认自动打开浏览器，如系统支持）
#   ./一键启动.sh --no-open    仅启动，不打开浏览器（服务器/无桌面环境推荐）
#   AID_MATCH_NO_TERMINAL=1 ./一键启动.sh   不弹出后端/前端日志窗口，日志仅写文件
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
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

# ---------- GUI 直接拉起检测：脚本结束时保持窗口，避免“终端一闪而过” ----------
GUI_LAUNCH=0
if [ -t 0 ]; then
  parent_comm="$(ps -o comm= -p "$PPID" 2>/dev/null | tr -d '[:space:]' || true)"
  case "$parent_comm" in
    *gnome-terminal*|*xterm*|*konsole*|*xfce4-terminal*|*tilix*|*kgx*|*mate-terminal*|*lxterminal*|*qterminal*) GUI_LAUNCH=1 ;;
  esac
  if [ "$GUI_LAUNCH" -eq 0 ]; then
    parent_cmd="$(tr '\0' ' ' < "/proc/$PPID/cmdline" 2>/dev/null || true)"
    case "$parent_cmd" in
      *gnome-terminal*|*xterm*|*konsole*|*xfce4-terminal*) GUI_LAUNCH=1 ;;
    esac
  fi
fi

pause_before_exit() {
  local rc=$?
  if [ "$GUI_LAUNCH" -eq 1 ] && [ -t 0 ]; then
    echo ""
    echo "------------------------------------------------------------"
    if [ "$rc" -eq 0 ]; then
      ok "  一键启动流程执行完毕（服务已在后台运行，后端/前端窗口保持打开）。"
    else
      err "  一键启动失败（退出码 $rc），请查看上方报错信息。"
    fi
    # 限时停留：避免每次双击都残留一个永久等待回车的窗口、越积越多互相遮挡。
    # 后端/前端日志窗口是独立终端，关闭本窗口不会影响已启动的服务。
    echo "  本窗口 20 秒后自动关闭；按回车键可立即关闭。"
    read -r -t 20 _ || true
  fi
}
trap pause_before_exit EXIT

echo ""
echo "============================================================"
ok  "  知策 · 江西省智能帮扶系统  |  一键启动"
echo "============================================================"
info "正在检查并启动服务，请稍候..."

# ---------- 1. 依赖检测 ----------
# 注意：从文件管理器右键「以程序方式运行」时，进程的 PATH 可能是干净的系统路径，
# 看不到 WorkBuddy/nvm 等目录下的 Node.js。这里主动探测常见安装位置，补全 PATH 后再检测。
resolve_npm() {
  local candidate found=""
  # 1) 当前 PATH 里若有 npm，直接用
  candidate="$(command -v npm 2>/dev/null || true)"
  if [ -n "$candidate" ] && [ -x "$candidate" ]; then
    echo "$candidate"; return 0
  fi
  # 2) 常见安装位置（WorkBuddy 内置 Node、nvm、系统路径等），按优先级取第一个可用
  local candidates=()
  for candidate in \
    "$HOME"/.workbuddy/binaries/node/versions/*/bin/npm \
    "$HOME"/.nvm/versions/node/*/bin/npm \
    "$HOME"/.local/bin/npm \
    /usr/local/bin/npm /usr/bin/npm; do
    [ -x "$candidate" ] && candidates+=("$candidate")
  done
  # 版本目录按名称倒序（取较新的版本）
  if [ "${#candidates[@]}" -gt 0 ]; then
    found="$(printf '%s\n' "${candidates[@]}" | sort -r | head -n 1)"
    echo "$found"; return 0
  fi
  return 1
}

NPM_BIN="$(resolve_npm || true)"
if [ -z "$NPM_BIN" ]; then
  err "错误：未检测到 Node.js / npm，请先安装 Node.js 20+。"
  exit 1
fi
# 把 npm 所在目录加入 PATH：npm 的 shebang 是 env node，前端子进程需要能找到 node
export PATH="$(dirname "$NPM_BIN"):$PATH"

command -v docker >/dev/null 2>&1 || { err "错误：未检测到 docker，请先安装 Docker Engine / Docker Desktop。"; exit 1; }
docker compose version >/dev/null 2>&1 || { err "错误：未检测到 docker compose 插件。"; exit 1; }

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

# ---------- Docker 守护进程检测 / 自动启动 ----------
docker_ready() {
  docker info >/dev/null 2>&1 && return 0
  # Docker Desktop 场景下若默认 context 指向不存在的 /var/run/docker.sock，自动尝试 desktop-linux
  if [ -z "${DOCKER_CONTEXT:-}" ] && DOCKER_CONTEXT=desktop-linux docker info >/dev/null 2>&1; then
    export DOCKER_CONTEXT=desktop-linux
    return 0
  fi
  return 1
}

ensure_docker_daemon() {
  docker_ready && return 0
  warn "Docker 服务未运行，正在尝试自动启动 Docker Desktop（首次启动可能需要 30~90 秒）..."
  local wait_limit=5
  if docker desktop version >/dev/null 2>&1; then
    if timeout 150 docker desktop start --timeout 120 >/dev/null 2>&1; then wait_limit=45; fi
  elif [ -x /opt/docker-desktop/bin/docker-desktop ]; then
    wait_limit=45
    ( setsid /opt/docker-desktop/bin/docker-desktop >/dev/null 2>&1 < /dev/null & )
  elif command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files 2>/dev/null | grep -q '^docker\.service'; then
    if systemctl start docker >/dev/null 2>&1 || sudo -n systemctl start docker >/dev/null 2>&1; then wait_limit=45; fi
  elif command -v service >/dev/null 2>&1 && [ -x /etc/init.d/docker ]; then
    if service docker start >/dev/null 2>&1 || sudo -n service docker start >/dev/null 2>&1; then wait_limit=45; fi
  fi
  local i=0
  while [ "$i" -lt "$wait_limit" ]; do
    docker_ready && return 0
    sleep 2
    i=$((i + 1))
  done
  docker_ready
}

if ! ensure_docker_daemon; then
  err "错误：无法连接 Docker daemon，自动启动 Docker Desktop 失败。"
  info "请先手动启动 Docker Desktop（应用菜单，或终端执行：docker desktop start），待其就绪后重新运行本脚本。"
  info "若本机使用原生 Docker Engine，请先执行：sudo systemctl start docker"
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
if [ $? -ne 0 ]; then
  err "错误：PostgreSQL 容器启动失败，请检查 Docker Desktop 状态与 compose 配置。"
  info "可执行 docker compose -f $COMPOSE_FILE ps 查看容器状态。"
  exit 1
fi
ok "      PostgreSQL 容器已就绪（Docker Desktop 中 aid_match_postgres 正在运行）。"

# ---------- 3. 端口/进程/终端工具函数 ----------
port_listening() {
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -tln 2>/dev/null | grep -qE ":${port}[[:space:]]"
  elif command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1
  else
    return 1
  fi
}

# 是否有可用的图形终端可弹出后端/前端日志窗口
TERMINAL_BIN=""
USE_TERMINAL=0
if [ "${AID_MATCH_NO_TERMINAL:-0}" != "1" ] && { [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; }; then
  for _term in gnome-terminal kgx konsole xfce4-terminal tilix mate-terminal x-terminal-emulator xterm; do
    if command -v "$_term" >/dev/null 2>&1; then TERMINAL_BIN="$(command -v "$_term")"; break; fi
  done
fi
[ -n "$TERMINAL_BIN" ] && USE_TERMINAL=1

# 屏幕足够大时，把后端/前端窗口分上下摆在屏幕右侧，主窗口留在左侧始终可见
SCREEN_W=0; SCREEN_H=0
if command -v xdpyinfo >/dev/null 2>&1; then
  _dims="$(xdpyinfo 2>/dev/null | awk '/dimensions:/{print $2; exit}')"
  SCREEN_W="${_dims%x*}"; SCREEN_H="${_dims#*x}"
  case "$SCREEN_W" in ''|*[!0-9]*) SCREEN_W=0;; esac
  case "$SCREEN_H" in ''|*[!0-9]*) SCREEN_H=0;; esac
fi
BACKEND_GEOM=""; FRONTEND_GEOM=""
if [ "$SCREEN_W" -ge 1800 ] && [ "$SCREEN_H" -ge 1000 ]; then
  BACKEND_GEOM="80x17+$((SCREEN_W - 900))+50"
  FRONTEND_GEOM="80x17+$((SCREEN_W - 900))+$((SCREEN_H - 580))"
fi

# 补全会话 D-Bus 地址，保证从文件管理器双击启动时也能拉起 gnome-terminal
if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ]; then
  _bus_socket="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/bus"
  if [ -S "$_bus_socket" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$_bus_socket"
  fi
fi

# 生成可见终端窗口内使用的启动器（记录真实 PID + 实时日志同时落盘）
write_terminal_launchers() {
  cat > "$STORAGE_DIR/.run_backend.sh" <<'LAUNCH'
#!/usr/bin/env bash
# 由 一键启动.sh 自动生成：在可见终端窗口中运行后端服务
cd "$1" || { echo "无法进入目录: $1"; sleep 5; exit 1; }
pidfile="$2"; logfile="$3"; extra_path="$4"
shift 4
[ -n "$extra_path" ] && export PATH="$extra_path:$PATH"
# 清除外部代理环境变量：模型服务与内部接口均直连，避免桌面/全局代理残留导致连接失败
unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY
echo $$ > "$pidfile"
printf '\033]0;知策·智能帮扶 - 后端 (8010)\007'
"$@" 2>&1 | tee "$logfile"
exit ${PIPESTATUS[0]}
LAUNCH
  cat > "$STORAGE_DIR/.run_frontend.sh" <<'LAUNCH'
#!/usr/bin/env bash
# 由 一键启动.sh 自动生成：在可见终端窗口中运行前端服务
cd "$1" || { echo "无法进入目录: $1"; sleep 5; exit 1; }
pidfile="$2"; logfile="$3"; extra_path="$4"
shift 4
[ -n "$extra_path" ] && export PATH="$extra_path:$PATH"
# 清除外部代理环境变量：前端与内部接口均直连，避免桌面/全局代理残留干扰
unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY
echo $$ > "$pidfile"
printf '\033]0;知策·智能帮扶 - 前端 (5173)\007'
"$@" 2>&1 | tee "$logfile"
exit ${PIPESTATUS[0]}
LAUNCH
  chmod +x "$STORAGE_DIR/.run_backend.sh" "$STORAGE_DIR/.run_frontend.sh" 2>/dev/null || true
}

launch_terminal() {
  local geom="$1" title="$2" launcher="$3" workdir="$4" pidfile="$5" logfile="$6" extra_path="$7"
  shift 7
  local tbase
  tbase="$(basename "$TERMINAL_BIN")"
  local -a term_cmd
  case "$tbase" in
    gnome-terminal*)
      term_cmd=("$TERMINAL_BIN")
      [ -n "$geom" ] && term_cmd+=("--geometry=$geom")
      term_cmd+=(--title="$title" -- bash "$launcher" "$workdir" "$pidfile" "$logfile" "$extra_path" "$@")
      ;;
    konsole)
      term_cmd=("$TERMINAL_BIN")
      [ -n "$geom" ] && term_cmd+=(-geometry "$geom")
      term_cmd+=(-p "tabtitle=$title" -e bash "$launcher" "$workdir" "$pidfile" "$logfile" "$extra_path" "$@")
      ;;
    *)
      term_cmd=("$TERMINAL_BIN")
      [ -n "$geom" ] && term_cmd+=(-geometry "$geom")
      term_cmd+=(-T "$title" -e bash "$launcher" "$workdir" "$pidfile" "$logfile" "$extra_path" "$@")
      ;;
  esac
  "${term_cmd[@]}" >/dev/null 2>&1 &
  return 0
}

wait_pidfile() {
  local f="$1" i max="${2:-25}"
  for i in $(seq 1 "$max"); do
    [ -s "$f" ] && return 0
    sleep 0.2
  done
  return 1
}

# 脱离终端启动后台进程，并把「exec 之后的真实 PID」写入 pidfile（无桌面/无法弹窗时使用）。
# 不能直接用 $!：setsid 在部分环境（后台任务已成为进程组组长时）会二次 fork，$! 记录到的只是立即退出的父进程。
start_detached() {
  local workdir="$1" logfile="$2" pidfile="$3"
  shift 3
  rm -f "$pidfile"
  if command -v setsid >/dev/null 2>&1; then
    ( cd "$workdir" && exec setsid bash -c 'unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY; echo $$ > "$1"; shift; exec "$@"' _ "$pidfile" "$@" ) \
      > "$logfile" 2>&1 < /dev/null &
  else
    ( cd "$workdir" && exec nohup bash -c 'unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY; echo $$ > "$1"; shift; exec "$@"' _ "$pidfile" "$@" ) \
      > "$logfile" 2>&1 < /dev/null &
  fi
  wait_pidfile "$pidfile" 25 || true
  return 0
}

record_pids() {
  "$PYTHON_BIN" - "$PID_FILE" "$1" "$2" <<'PY'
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

write_terminal_launchers
BACKEND_PID=""
FRONTEND_PID=""

# ---------- 4. 启动本机后端 ----------
if port_listening "$API_PORT"; then
  info "[2/3] 本机后端已在端口 $API_PORT 运行，跳过重复启动。"
else
  if [ "$USE_TERMINAL" -eq 1 ]; then
    info "[2/3] 启动本机 FastAPI 后端 (端口 $API_PORT, Python: $PYTHON_BIN)"
    info "      后端运行日志将在独立终端窗口显示（标题：知策·智能帮扶 - 后端 (8010)）..."
    rm -f "$STORAGE_DIR/.backend.pid"
    launch_terminal "$BACKEND_GEOM" "知策·智能帮扶 - 后端 (8010)" "$STORAGE_DIR/.run_backend.sh" \
      "$BACKEND_DIR" "$STORAGE_DIR/.backend.pid" "$BACKEND_LOG" "$(dirname "$PYTHON_BIN")" \
      "$PYTHON_BIN" -X utf8 -m uvicorn app.main:app \
      --host 0.0.0.0 --port "$API_PORT" --reload --reload-dir app
    if ! wait_pidfile "$STORAGE_DIR/.backend.pid" 25; then
      warn "后端终端窗口未能打开，自动改为后台日志模式（日志：$BACKEND_LOG）。"
      start_detached "$BACKEND_DIR" "$BACKEND_LOG" "$STORAGE_DIR/.backend.pid" \
        "$PYTHON_BIN" -X utf8 -m uvicorn app.main:app \
        --host 0.0.0.0 --port "$API_PORT" --reload --reload-dir app
    fi
  else
    info "[2/3] 启动本机 FastAPI 后端 (端口 $API_PORT, Python: $PYTHON_BIN)..."
    start_detached "$BACKEND_DIR" "$BACKEND_LOG" "$STORAGE_DIR/.backend.pid" \
      "$PYTHON_BIN" -X utf8 -m uvicorn app.main:app \
      --host 0.0.0.0 --port "$API_PORT" --reload --reload-dir app
  fi
  sleep 1
  BACKEND_PID="$(cat "$STORAGE_DIR/.backend.pid" 2>/dev/null || true)"
fi

# ---------- 5. 启动本机前端 ----------
if port_listening "$FRONT_PORT"; then
  info "[3/3] 本机前端已在端口 $FRONT_PORT 运行，跳过重复启动。"
else
  if [ "$USE_TERMINAL" -eq 1 ]; then
    info "[3/3] 启动本机 Vue3 前端工作台 (端口 $FRONT_PORT, Vite 热更新)"
    info "      前端运行日志将在独立终端窗口显示（标题：知策·智能帮扶 - 前端 (5173)）..."
    rm -f "$STORAGE_DIR/.frontend.pid"
    launch_terminal "$FRONTEND_GEOM" "知策·智能帮扶 - 前端 (5173)" "$STORAGE_DIR/.run_frontend.sh" \
      "$FRONTEND_DIR" "$STORAGE_DIR/.frontend.pid" "$FRONTEND_LOG" "$(dirname "$NPM_BIN")" \
      "$NPM_BIN" run dev
    if ! wait_pidfile "$STORAGE_DIR/.frontend.pid" 25; then
      warn "前端终端窗口未能打开，自动改为后台日志模式（日志：$FRONTEND_LOG）。"
      start_detached "$FRONTEND_DIR" "$FRONTEND_LOG" "$STORAGE_DIR/.frontend.pid" \
        "$NPM_BIN" run dev
    fi
  else
    info "[3/3] 启动本机 Vue3 前端工作台 (端口 $FRONT_PORT, Vite 热更新)..."
    start_detached "$FRONTEND_DIR" "$FRONTEND_LOG" "$STORAGE_DIR/.frontend.pid" \
      "$NPM_BIN" run dev
  fi
  sleep 1
  FRONTEND_PID="$(cat "$STORAGE_DIR/.frontend.pid" 2>/dev/null || true)"
fi

record_pids "$BACKEND_PID" "$FRONTEND_PID"

# ---------- 6. 健康检查 ----------
info "正在等待前后端健康检查通过..."
# 健康检查不依赖系统代理（避免 http_proxy 拦截 127.0.0.1），curl / wget / Python 依次兜底
http_ok() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 2 --noproxy '*' "$1" >/dev/null 2>&1
  elif command -v wget >/dev/null 2>&1; then
    wget -q -T 2 -t 1 --no-proxy -O /dev/null "$1" >/dev/null 2>&1
  else
    "$PYTHON_BIN" -c 'import sys, urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open(sys.argv[1], timeout=2).read(1)' "$1" >/dev/null 2>&1
  fi
}
api_ready=0 front_ready=0
for _ in $(seq 1 40); do
  [ "$api_ready" -eq 0 ] && http_ok "http://127.0.0.1:${API_PORT}/health" && api_ready=1
  [ "$front_ready" -eq 0 ] && http_ok "http://127.0.0.1:${FRONT_PORT}/" && front_ready=1
  [ "$api_ready" -eq 1 ] && [ "$front_ready" -eq 1 ] && break
  if [ "$api_ready" -eq 0 ] && [ -n "$BACKEND_PID" ] && ! kill -0 "$BACKEND_PID" 2>/dev/null; then
    warn "后端进程 (PID $BACKEND_PID) 已提前退出。"
    break
  fi
  if [ "$front_ready" -eq 0 ] && [ -n "$FRONTEND_PID" ] && ! kill -0 "$FRONTEND_PID" 2>/dev/null; then
    warn "前端进程 (PID $FRONTEND_PID) 已提前退出。"
    break
  fi
  sleep 1
done
if [ "$api_ready" -eq 0 ] || [ "$front_ready" -eq 0 ]; then
  err "错误：服务未能在预期时间内就绪 (API=$api_ready, 前端=$front_ready)。"
  info "后端日志：$BACKEND_LOG"; info "前端日志：$FRONTEND_LOG"
  if [ -s "$BACKEND_LOG" ]; then
    echo "----- 后端日志（最后 20 行）-----"
    tail -n 20 "$BACKEND_LOG" || true
  fi
  if [ -s "$FRONTEND_LOG" ]; then
    echo "----- 前端日志（最后 20 行）-----"
    tail -n 20 "$FRONTEND_LOG" || true
  fi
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
if [ "$USE_TERMINAL" -eq 1 ]; then
  info "  后端终端窗口：知策·智能帮扶 - 后端 (8010)   （日志：$BACKEND_LOG）"
  info "  前端终端窗口：知策·智能帮扶 - 前端 (5173)   （日志：$FRONTEND_LOG）"
else
  info "  后端日志: $BACKEND_LOG"
  info "  前端日志: $FRONTEND_LOG"
fi
warn "提示：如需关闭系统请运行 ./一键关闭.sh；日志目录 backend/storage/。"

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
