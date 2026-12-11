"""局域网模式配置回归测试。

确保后端、前端、容器与启动/关闭脚本都绑定到所有网卡（0.0.0.0），
使同一局域网的同事可以直接访问工作台与 API。
"""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def test_compose_ports_bind_all_interfaces():
    compose = _read("deploy/docker-compose.yml")
    assert '"${BIND_HOST:-0.0.0.0}:${API_PORT:-8000}:8000"' in compose
    assert '"${BIND_HOST:-0.0.0.0}:${FRONTEND_PORT:-5173}:80"' in compose
    # 不允许任何服务再被硬编码到仅本机回环地址
    assert not re.search(r'127\.0\.0\.1:\$\{(API_PORT|FRONTEND_PORT)\}', compose)


def test_bind_host_is_configurable():
    example = _read("deploy/.env.example")
    assert "BIND_HOST=0.0.0.0" in example
    assert "BIND_HOST=127.0.0.1" in example  # 提供回退说明


def test_dev_startup_binds_all_interfaces():
    dev = _read("start_dev.ps1")
    assert "--host 0.0.0.0" in dev
    assert "--host 127.0.0.1" not in dev
    assert "Get-NetIPAddress" in dev  # 打印局域网地址供同事访问
    assert "局域网" in dev


def test_frontend_dev_script_binds_all_interfaces():
    package = json.loads(_read("frontend/package.json"))
    assert "--host 0.0.0.0" in package["scripts"]["dev"]


def test_backend_container_binds_all_interfaces():
    dockerfile = _read("backend/Dockerfile")
    assert '"--host", "0.0.0.0"' in dockerfile
    # CORS 收紧为显式白名单 + 局域网私网正则，严禁通配符 * 与 credentials 并存
    main_src = _read("backend/app/main.py")
    assert 'allow_origins=["*"]' not in main_src
    assert "allow_origin_regex=_cors_origin_regex" in main_src


def test_start_and_stop_scripts_advertise_lan_mode():
    start = _read("一键启动.cmd")
    stop = _read("一键关闭.cmd")
    for script in (start, stop):
        assert "Get-NetIPAddress" in script  # 与局域网地址解析保持一致
    assert "LAN mode is enabled" in start
    assert "http://%lanip%:%frontport%/" in start
    assert "LAN access is now closed" in stop


def test_containers_do_not_auto_start_when_docker_desktop_opens():
    """容器不得随 Docker 引擎启动而自愈拉起，只能由一键启动脚本显式拉起。"""
    compose = _read("deploy/docker-compose.yml")
    # 共 4 个服务（postgres / redis / api / frontend）
    assert compose.count("container_name:") == 3  # postgres / redis / api 显式命名
    assert "  frontend:" in compose
    # unless-stopped 会让引擎重启后自动拉起容器，桌面开发场景不需要
    assert "restart: unless-stopped" not in compose
    # 4 个服务均显式禁用自动重启
    assert compose.count('restart: "no"') == 4
