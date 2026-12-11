#!/usr/bin/env bash
# Linux / macOS 一键部署脚本（Docker Compose）
# 用法：
#   ./deploy.sh              启动并等待健康检查
#   ./deploy.sh down         停止（保留数据卷）
#   ./deploy.sh logs         跟踪 API 日志
#   ./deploy.sh ps           查看容器状态
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="$ROOT_DIR/deploy/docker-compose.yml"
LINUX_OVERLAY="$ROOT_DIR/deploy/docker-compose.linux.yml"
ENV_FILE="$ROOT_DIR/deploy/.env"

if ! command -v docker >/dev/null 2>&1; then
  echo "未检测到 docker，请先安装 Docker Engine 与 Compose 插件。" >&2
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "未检测到 docker compose 插件，请安装 docker-compose-plugin。" >&2
  exit 1
fi

if [ ! -f "$ENV_FILE" ]; then
  cp "$ROOT_DIR/deploy/.env.example" "$ENV_FILE"
  echo "已从 .env.example 生成 deploy/.env，请修改其中的数据库密码与模型服务地址后重新执行。" >&2
  exit 1
fi

# 从 .env 读取配置值（去除 Windows 换行符），读不到时使用默认值
read_env() {
  local key="$1" default="$2" value
  value="$(grep -E "^[[:space:]]*${key}=" "$ENV_FILE" | tail -n 1 | cut -d= -f2- | tr -d '\r' || true)"
  printf '%s' "${value:-$default}"
}

compose() {
  docker compose -f "$COMPOSE_FILE" -f "$LINUX_OVERLAY" --env-file "$ENV_FILE" --profile docker-app "$@"
}

case "${1:-up}" in
  up)
    compose up -d --build --wait --wait-timeout 180
    compose ps
    echo
    echo "部署完成："
    echo "  工作台   http://<本机IP>:$(read_env FRONTEND_PORT 5173)/"
    echo "  API 文档 http://<本机IP>:$(read_env API_PORT 8000)/docs"
    ;;
  down)
    compose down
    ;;
  logs)
    compose logs -f api
    ;;
  ps)
    compose ps
    ;;
  *)
    echo "未知命令：$1（可用：up | down | logs | ps）" >&2
    exit 1
    ;;
esac
