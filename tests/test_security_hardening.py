"""安全基线加固回归测试：覆盖 CORS 白名单、%00 控制字节拦截、安全响应头、Vite 版本与生产静态部署配置。"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


def test_cors_blocks_external_and_null_origins_but_allows_lan():
    """CORS 严禁放行外部恶意 Origin 或 Origin: null，仅放行本机与内网私网源且绝不返回通配符 *。"""
    with TestClient(app) as client:
        for bad_origin in ("https://evil.com", "null", "http://attacker.example:5173"):
            r = client.get("/health", headers={"Origin": bad_origin})
            assert r.status_code == 200
            acao = r.headers.get("access-control-allow-origin")
            assert acao is None or acao != "*", f"bad origin {bad_origin} got {acao}"
            assert acao != bad_origin

        for ok_origin in ("http://127.0.0.1:5173", "http://localhost:5180", "http://192.168.10.28:5173"):
            r = client.get("/health", headers={"Origin": ok_origin})
            assert r.status_code == 200
            assert r.headers.get("access-control-allow-origin") == ok_origin
            assert r.headers.get("access-control-allow-credentials") == "true"


def test_nul_and_control_bytes_in_path_return_400_not_500():
    """路径中含 %00 等控制字节时必须直接返回 400，不得触发 500 内部错误。"""
    with TestClient(app) as client:
        for path in (
            "/api/v1/policy-measures/SES%00_test",
            "/api/v1/conversations/SES%00_test",
            "/api/v1/conversations/SES%0a_test",
        ):
            r = client.get(path)
            assert r.status_code == 400
            assert r.json()["error"]["code"] == "INVALID_PATH_CHARACTER"


def test_security_response_headers_present():
    """所有响应必须携带基础安全响应头（CSP/nosniff/DENY/no-referrer），HTTPS 场景补齐 HSTS。"""
    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("x-frame-options") == "DENY"
        assert r.headers.get("referrer-policy") == "no-referrer"
        assert "default-src 'self'" in (r.headers.get("content-security-policy") or "")

        r_https = client.get("/health", headers={"X-Forwarded-Proto": "https"})
        assert "max-age=31536000" in (r_https.headers.get("strict-transport-security") or "")


def test_frontend_vite_version_sourcemap_and_nginx_static_hardening():
    """前端依赖须锁定 vite >= 5.4.21、生产构建关闭 sourcemap、Nginx 禁版本号与 .map 并下发安全头。"""
    pkg = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    vite_spec = pkg["devDependencies"]["vite"]
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", vite_spec)
    assert m is not None
    ver_tuple = tuple(int(x) for x in m.groups())
    assert ver_tuple >= (5, 4, 21), f"vite version too old: {vite_spec}"

    vite_cfg = (ROOT / "frontend" / "vite.config.ts").read_text(encoding="utf-8")
    assert "sourcemap: false" in vite_cfg

    nginx_conf = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    assert "server_tokens off" in nginx_conf
    assert "X-Content-Type-Options" in nginx_conf
    assert "X-Frame-Options" in nginx_conf
    assert r"\.map$" in nginx_conf

    backend_dockerfile = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "--no-server-header" in backend_dockerfile
