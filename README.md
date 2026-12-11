# zhinengbangfu-docker

一个基于 **Vue 3 + FastAPI + PostgreSQL/pgvector** 的 Docker 化应用骨架，支持 Windows 与 Linux 部署。

> 本仓库仅用于代码版本管理与私有部署备份，具体业务功能请以实际运行结果为准。

## 目录结构

```text
.
├── backend/                 # FastAPI 服务（Python 3.11）
├── frontend/                # Vue 3 + Vite 前端
├── contracts/               # 规则 DSL JSON Schema
├── migrations/              # PostgreSQL + pgvector 初始化 SQL
├── deploy/
│   ├── docker-compose.yml       # 基础编排（PostgreSQL、Redis、API、前台）
│   ├── docker-compose.linux.yml # Linux 覆盖文件
│   └── .env.example             # 环境变量样例
├── deploy.sh                # Linux / macOS 部署脚本
├── start_dev.ps1            # Windows 本地开发启动脚本
├── 一键启动.cmd / 一键关闭.cmd   # Windows 图形化启停
└── tests/                   # 后端自动化测试
```

## 环境要求

| 组件 | 版本 |
|---|---|
| Docker Engine | 24+ |
| Docker Compose | v2.20+（`docker compose` 插件） |
| Python（可选，本地调试） | 3.11+ |
| Node.js（可选，前端开发） | 20+ |

## Linux 部署

```bash
git clone https://github.com/miskiki/zhinengbangfu-docker.git
cd zhinengbangfu-docker

# 1. 生成环境变量文件并修改数据库密码、模型服务地址
cp deploy/.env.example deploy/.env
vi deploy/.env

# 2. 一键部署（构建镜像并等待健康检查）
chmod +x deploy.sh
./deploy.sh
```

`deploy.sh` 等价于：

```bash
docker compose \
  -f deploy/docker-compose.yml \
  -f deploy/docker-compose.linux.yml \
  --env-file deploy/.env \
  up -d --build --wait
```

常用命令：

```bash
./deploy.sh ps      # 查看状态
./deploy.sh logs    # 跟踪 API 日志
./deploy.sh down    # 停止（保留数据卷）
```

启动后访问：

- 工作台：`http://<服务器IP>:5173/`
- API 文档：`http://<服务器IP>:8000/docs`

### Linux 部署说明

- `deploy/docker-compose.linux.yml` 重新定义了政策样本目录挂载，使用 Compose 的 OR 语法（`../${POLICY_DIR:-政策文件}`），目录不存在时自动创建，不会因中文路径或缺失目录导致挂载失败。
- 可通过 `POLICY_DIR` 指定政策目录，例如 `POLICY_DIR=policy_files ./deploy.sh`。
- 容器内已设置 `TZ=Asia/Shanghai`，日志时间与北京时间一致。
- 若服务器使用非 80/5173 端口，请在 `deploy/.env` 中修改 `FRONTEND_PORT` 与 `API_PORT`，并放行对应防火墙端口。
- 前端 Nginx 已通过 `/api/`、`/health` 反向代理到 `api:8000`，无需额外配置跨域。

## Windows 运行（推荐方案 A：PostgreSQL 容器底座 + 本机前后端热重载）

Windows 下默认仅在 Docker 中运行 `postgres`（`aid_match_postgres`，映射 `127.0.0.1:5432`），`backend`（FastAPI `--reload`）与 `frontend`（Vite HMR）直接在本机以源码方式运行，修改代码保存即自动热生效，无需重建 `api` / `frontend` 容器：

```powershell
# 一键拉起 postgres 容器 + 本机后端(8010) + 本机前端(5173)
.\一键启动.cmd
# 或
.\start_dev.ps1

# 一键停止本机前后端进程与 postgres 容器（数据库卷与原件保留）
.\一键关闭.cmd
```

如需在 Windows 下启用全量四容器打包模式，可执行 `docker compose -f deploy/docker-compose.yml --env-file deploy/.env --profile docker-app up -d --build --wait`。

## 环境变量

主要变量见 `deploy/.env.example`：

| 变量 | 说明 | 默认值 |
|---|---|---|
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | 数据库配置，生产环境务必修改密码 | `aid_match_db` / `aid_admin` / — |
| `BIND_HOST` | 监听地址，`0.0.0.0` 为局域网可访问 | `0.0.0.0` |
| `API_PORT` / `FRONTEND_PORT` | 对外端口 | `8000` / `5173` |
| `CHAT_MODEL_ENDPOINT` | 对话模型服务地址（OpenAI 兼容） | — |
| `EMBEDDING_MODEL_ENDPOINT` | 嵌入模型服务地址 | — |
| `RERANKER_MODEL_ENDPOINT` | 重排模型服务地址 | — |
| `POLICY_DIR` | 政策样本目录（Linux 覆盖文件使用） | `政策文件` |

## 本地开发与测试

```bash
# 后端
cd backend
pip install -r requirements.txt
python -m uvicorn app.main:app --host 0.0.0.0 --port 8010 --reload

# 前端
cd frontend
npm install
npm run dev

# 测试
python -m pytest tests -q
```

## 数据与备份

- PostgreSQL 数据、Redis 数据、上传原件均保存在 Docker 命名卷（`pgdata`、`redisdata`、`storage_data`）中，`docker compose down` 不会删除数据；如需彻底清理请显式执行 `docker compose down -v`。
- 版本更新前建议先备份数据卷，再执行 `docker compose up -d --build`。
- 政策样本目录（`政策文件/`）与本地 `deploy/.env` 不纳入版本库，请各自单独备份。

## 同步到云端

Windows 下修改代码后，可在项目根目录执行：

```powershell
.\sync_to_github.ps1
```

脚本会把源码与配置同步到本仓库 `main` 分支（自动排除依赖目录、构建产物、政策数据与本地 `.env`），并自动提交、推送。
