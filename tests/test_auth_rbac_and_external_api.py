"""认证（邮箱账号 + 密码 + 图形验证码）、RBAC 角色权限、账号间会话隔离与外部局域网 HMAC 校验测试。"""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import settings  # noqa: E402
from app.infrastructure.db.models import UserAccount, UserAuthSession  # noqa: E402
from app.infrastructure.db.session import AsyncSessionLocal  # noqa: E402
from app.infrastructure.security.auth import _captcha_store, compute_external_signature  # noqa: E402
from app.main import app  # noqa: E402

pytestmark = pytest.mark.strict_auth


def _signed_headers(
    method: str,
    path_with_query: str,
    body_bytes: bytes = b"",
    *,
    api_key: str | None = None,
    api_secret: str | None = None,
    timestamp: str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """按局域网外部接口规范生成带时间戳、Nonce 与 HMAC-SHA256 签名的请求头。"""
    key = api_key or settings.EXTERNAL_API_DEFAULT_KEY
    secret = api_secret or settings.EXTERNAL_API_DEFAULT_SECRET
    ts = timestamp or str(int(time.time()))
    nc = nonce or secrets.token_hex(12)
    sig = compute_external_signature(
        api_secret=secret,
        method=method,
        path_with_query=path_with_query,
        timestamp=ts,
        nonce=nc,
        body_bytes=body_bytes,
    )
    return {
        "X-API-Key": key,
        "X-Timestamp": ts,
        "X-Nonce": nc,
        "X-Signature": sig,
    }


def _issue_captcha(client: TestClient) -> tuple[str, str]:
    """调用真实图形验证码接口，并返回 captcha_id 与服务端记录的正确字符。"""
    res = client.get("/api/v1/auth/captcha")
    assert res.status_code == 200, res.text
    payload = res.json()
    cid = payload["captcha_id"]
    assert payload["image_data_url"].startswith("data:image/svg+xml;base64,")
    expected_code, _ = _captcha_store[cid]
    return cid, expected_code


def _login(client: TestClient, account: str, password: str) -> tuple[str, dict]:
    """使用邮箱账号 + 密码 + 图形验证码登录并返回 Bearer Token 与用户档案。"""
    cid, code = _issue_captcha(client)
    res = client.post(
        "/api/v1/auth/login",
        json={"account": account, "password": password, "captcha_id": cid, "captcha_code": code},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    return data["access_token"], data["user"]


def _clear_all_users() -> None:
    """清空测试库中的账号与登录会话表，模拟全新机器首次部署的空库状态。"""

    async def _wipe() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(UserAuthSession))
            await db.execute(delete(UserAccount))
            await db.commit()

    asyncio.run(_wipe())


def _register(client: TestClient, account: str, password: str, display_name: str = "测试账号") -> dict:
    """使用邮箱账号 + 密码 + 图形验证码执行自助注册并返回响应 JSON。"""
    cid, code = _issue_captcha(client)
    res = client.post(
        "/api/v1/auth/register",
        json={
            "account": account,
            "password": password,
            "display_name": display_name,
            "captcha_id": cid,
            "captcha_code": code,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def _ensure_admin_token(client: TestClient) -> tuple[str, dict]:
    """确保测试库存在本地管理员账号并返回其登录令牌与档案（兼容空库首个注册即管理员与存量默认管理员）。"""
    status_res = client.get("/api/v1/auth/bootstrap-status")
    assert status_res.status_code == 200
    if status_res.json().get("needs_initial_admin"):
        reg = _register(client, settings.DEFAULT_ADMIN_USERNAME, settings.DEFAULT_ADMIN_PASSWORD, "初始本地管理员")
        assert reg["user"]["role"] == "admin"
        return reg["access_token"], reg["user"]
    return _login(client, settings.DEFAULT_ADMIN_USERNAME, settings.DEFAULT_ADMIN_PASSWORD)


def test_first_registered_user_becomes_default_local_admin_on_fresh_deploy():
    """新机器首次部署（空账号表）时，第一个新注册的账号自动成为默认本地管理员，后续注册账号严格为普通用户。"""
    first_admin_email = f"first_admin_{uuid.uuid4().hex[:6]}@zhice.com"
    second_user_email = f"second_user_{uuid.uuid4().hex[:6]}@zhice.com"
    with TestClient(app) as client:
        _clear_all_users()

        # 空库状态：提示需要初始化首个本地管理员
        bs_before = client.get("/api/v1/auth/bootstrap-status")
        assert bs_before.status_code == 200
        assert bs_before.json() == {"has_users": False, "needs_initial_admin": True}

        # 第 1 个注册账号 -> 自动成为默认本地管理员
        first_data = _register(client, first_admin_email, "FirstAdmin@2026", "首个部署管理员")
        assert first_data["is_initial_admin"] is True
        assert first_data["user"]["role"] == "admin"
        assert first_data["user"]["username"] == first_admin_email.lower()
        assert first_data["user"]["permissions"]["can_manage_models"] is True
        assert first_data["user"]["permissions"]["can_manage_users"] is True
        assert first_data["user"]["permissions"]["can_manage_api_clients"] is True

        hdr_admin = {"Authorization": f"Bearer {first_data['access_token']}"}
        assert client.get("/api/v1/models", headers=hdr_admin).status_code == 200
        assert client.get("/api/v1/admin/users", headers=hdr_admin).status_code == 200
        assert client.get("/api/v1/admin/api-clients", headers=hdr_admin).status_code == 200

        # 注册完首个管理员后，初始化状态立即关闭
        bs_after = client.get("/api/v1/auth/bootstrap-status")
        assert bs_after.status_code == 200
        assert bs_after.json() == {"has_users": True, "needs_initial_admin": False}

        # 第 2 个注册账号 -> 严格锁定为普通账号，禁止越权访问管理接口
        second_data = _register(client, second_user_email, "SecondUser@2026", "后续普通经办")
        assert second_data["is_initial_admin"] is False
        assert second_data["user"]["role"] == "user"
        assert second_data["user"]["permissions"]["can_manage_users"] is False

        hdr_user = {"Authorization": f"Bearer {second_data['access_token']}"}
        assert client.get("/api/v1/conversations", headers=hdr_user).status_code == 200
        assert client.get("/api/v1/models", headers=hdr_user).status_code == 403
        assert client.get("/api/v1/admin/users", headers=hdr_user).status_code == 403

        # 清理恢复默认管理员，避免影响后续测试按 DEFAULT_ADMIN_USERNAME 登录
        _clear_all_users()


def test_captcha_and_email_account_validation():
    """登录与注册必须校验图形验证码（一次性）及有效邮箱格式账号。"""
    with TestClient(app) as client:
        _ensure_admin_token(client)
        cid, code = _issue_captcha(client)

        # 错误验证码 -> 400
        bad_cap = client.post(
            "/api/v1/auth/login",
            json={
                "account": settings.DEFAULT_ADMIN_USERNAME,
                "password": settings.DEFAULT_ADMIN_PASSWORD,
                "captcha_id": cid,
                "captcha_code": "ZZZZ",
            },
        )
        assert bad_cap.status_code == 400

        # 验证码已被消耗，不能重复使用 -> 400
        reuse_cap = client.post(
            "/api/v1/auth/login",
            json={
                "account": settings.DEFAULT_ADMIN_USERNAME,
                "password": settings.DEFAULT_ADMIN_PASSWORD,
                "captcha_id": cid,
                "captcha_code": code,
            },
        )
        assert reuse_cap.status_code == 400

        # 非邮箱格式账号注册 -> 400
        cid2, code2 = _issue_captcha(client)
        bad_email = client.post(
            "/api/v1/auth/register",
            json={
                "account": "not_an_email",
                "password": "UserPass123",
                "display_name": "非法账号",
                "captcha_id": cid2,
                "captcha_code": code2,
            },
        )
        assert bad_email.status_code == 400


def test_unauthenticated_access_blocked_on_all_sensitive_endpoints():
    """未登录访问业务、管理与外部批量接口均必须返回 401，彻底消除 A01 越权风险。"""
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/v1/auth/captcha").status_code == 200
        assert client.get("/api/v1/auth/me").status_code == 401
        assert client.get("/api/v1/conversations").status_code == 401
        assert client.post("/api/v1/conversations", json={"mode": "agent"}).status_code == 401
        assert client.get("/api/v1/policy-measures").status_code == 401
        assert client.get("/api/v1/models").status_code == 401
        assert client.get("/api/v1/review-queue").status_code == 401
        assert client.get("/api/v1/admin/users").status_code == 401
        assert client.get("/api/v1/admin/api-clients").status_code == 401
        assert client.post("/api/v1/recommendations/batch", json={"raw_text": "测试"}).status_code == 401


def test_register_and_rbac_ordinary_user_cannot_access_admin_settings():
    """在系统已有首个管理员后，自助注册邮箱账号固定生成普通角色，可使用业务功能，但对模型/校核/导入/账号管理一律返回 403。"""
    email = f"user_{uuid.uuid4().hex[:8]}@zhice.test"
    with TestClient(app) as client:
        _ensure_admin_token(client)
        cid, code = _issue_captcha(client)
        reg = client.post(
            "/api/v1/auth/register",
            json={
                "account": email,
                "password": "UserPass123",
                "display_name": "测试普通经办",
                "captcha_id": cid,
                "captcha_code": code.lower(),  # 验证大小写不敏感
            },
        )
        assert reg.status_code == 201, reg.text
        reg_data = reg.json()
        assert reg_data["user"]["role"] == "user"
        assert reg_data["user"]["username"] == email.lower()
        assert reg_data["user"]["permissions"]["can_manage_models"] is False
        assert reg_data["user"]["permissions"]["can_manage_users"] is False

        headers = {"Authorization": f"Bearer {reg_data['access_token']}"}
        assert client.get("/api/v1/auth/me", headers=headers).status_code == 200
        assert client.get("/api/v1/policy-measures", headers=headers).status_code == 200
        assert client.get("/api/v1/conversations", headers=headers).status_code == 200

        assert client.get("/api/v1/models", headers=headers).status_code == 403
        assert client.get("/api/v1/models/embedding/reindex", headers=headers).status_code == 403
        assert client.get("/api/v1/review-queue", headers=headers).status_code == 403
        assert client.get("/api/v1/import-jobs", headers=headers).status_code == 403
        assert client.get("/api/v1/admin/users", headers=headers).status_code == 403
        assert client.get("/api/v1/admin/api-clients", headers=headers).status_code == 403

        assert client.post("/api/v1/auth/logout", headers=headers).status_code == 200
        assert client.get("/api/v1/auth/me", headers=headers).status_code == 401


def test_strict_session_isolation_between_accounts():
    """不同邮箱账号之间的会话列表、详情、删除、压缩与消息发送必须完全隔离，跨账号访问返回 403。"""
    email_a = f"alice_{uuid.uuid4().hex[:6]}@zhice.test"
    email_b = f"bob_{uuid.uuid4().hex[:6]}@zhice.test"
    with TestClient(app) as client:
        _ensure_admin_token(client)
        cid_a, code_a = _issue_captcha(client)
        res_a = client.post(
            "/api/v1/auth/register",
            json={
                "account": email_a,
                "password": "PasswordA1",
                "display_name": "经办甲",
                "captcha_id": cid_a,
                "captcha_code": code_a,
            },
        )
        cid_b, code_b = _issue_captcha(client)
        res_b = client.post(
            "/api/v1/auth/register",
            json={
                "account": email_b,
                "password": "PasswordB1",
                "display_name": "经办乙",
                "captcha_id": cid_b,
                "captcha_code": code_b,
            },
        )
        assert res_a.status_code == 201 and res_b.status_code == 201
        hdr_a = {"Authorization": f"Bearer {res_a.json()['access_token']}"}
        hdr_b = {"Authorization": f"Bearer {res_b.json()['access_token']}"}

        created = client.post("/api/v1/conversations", json={"mode": "recommend"}, headers=hdr_a)
        assert created.status_code == 200
        sid_a = created.json()["session_id"]

        list_a = [c["session_id"] for c in client.get("/api/v1/conversations", headers=hdr_a).json()["items"]]
        list_b = [c["session_id"] for c in client.get("/api/v1/conversations", headers=hdr_b).json()["items"]]
        assert sid_a in list_a
        assert sid_a not in list_b

        assert client.get(f"/api/v1/conversations/{sid_a}", headers=hdr_b).status_code == 403
        assert client.post(f"/api/v1/conversations/{sid_a}/compress", headers=hdr_b).status_code == 403
        assert (
            client.post(f"/api/v1/conversations/{sid_a}/messages", json={"text": "偷窥"}, headers=hdr_b).status_code
            == 403
        )
        assert client.delete(f"/api/v1/conversations/{sid_a}", headers=hdr_b).status_code == 403

        admin_tok, _ = _login(client, settings.DEFAULT_ADMIN_USERNAME, settings.DEFAULT_ADMIN_PASSWORD)
        hdr_admin = {"Authorization": f"Bearer {admin_tok}"}
        admin_list = [c["session_id"] for c in client.get("/api/v1/conversations", headers=hdr_admin).json()["items"]]
        assert sid_a not in admin_list
        assert client.get(f"/api/v1/conversations/{sid_a}", headers=hdr_admin).status_code == 403

        assert client.get(f"/api/v1/conversations/{sid_a}", headers=hdr_a).status_code == 200
        assert client.delete(f"/api/v1/conversations/{sid_a}", headers=hdr_a).status_code == 200


def test_admin_can_manage_users_and_deactivation_revokes_sessions():
    """管理员可管理所有系统设置与邮箱账号，停用目标账号后该账号已登录会话即时失效。"""
    target_email = f"staff_{uuid.uuid4().hex[:6]}@zhice.test"
    with TestClient(app) as client:
        admin_tok, admin_info = _ensure_admin_token(client)
        assert admin_info["role"] == "admin"
        hdr_admin = {"Authorization": f"Bearer {admin_tok}"}

        assert client.get("/api/v1/models", headers=hdr_admin).status_code == 200
        assert client.get("/api/v1/admin/users", headers=hdr_admin).status_code == 200

        c_res = client.post(
            "/api/v1/admin/users",
            json={
                "username": target_email,
                "password": "InitPass123",
                "display_name": "测试经办员",
                "role": "user",
                "department": "帮扶办",
            },
            headers=hdr_admin,
        )
        assert c_res.status_code == 201
        target_id = c_res.json()["user"]["user_id"]

        staff_tok, _ = _login(client, target_email, "InitPass123")
        hdr_staff = {"Authorization": f"Bearer {staff_tok}"}
        assert client.get("/api/v1/auth/me", headers=hdr_staff).status_code == 200

        upd = client.patch(f"/api/v1/admin/users/{target_id}", json={"is_active": False}, headers=hdr_admin)
        assert upd.status_code == 200
        assert client.get("/api/v1/auth/me", headers=hdr_staff).status_code == 401

        cid, code = _issue_captcha(client)
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"account": target_email, "password": "InitPass123", "captcha_id": cid, "captcha_code": code},
            ).status_code
            == 403
        )

        assert client.delete(f"/api/v1/admin/users/{target_id}", headers=hdr_admin).status_code == 200


def test_external_lan_hmac_verification_replay_and_tamper_protection():
    """外部批量接口局域网 HMAC-SHA256 校验：合法签名放行、篡改/重放/过期/错密钥全部拦截。"""
    with TestClient(app) as client:
        check_path = "/api/v1/external/auth-check"
        ok_hdrs = _signed_headers("GET", check_path)
        res_ok = client.get(check_path, headers=ok_hdrs)
        assert res_ok.status_code == 200, res_ok.text
        assert res_ok.json()["auth_mode"] == "api_client"

        assert client.get(check_path, headers=ok_hdrs).status_code == 401

        old_hdrs = _signed_headers("GET", check_path, timestamp=str(int(time.time()) - 600))
        assert client.get(check_path, headers=old_hdrs).status_code == 401

        batch_path = "/api/v1/recommendations/batch"
        body_bytes = json.dumps({"raw_text": "非家庭无关文本"}, ensure_ascii=False).encode("utf-8")
        batch_hdrs = _signed_headers("POST", batch_path, body_bytes)
        batch_hdrs["Content-Type"] = "application/json"
        res_batch = client.post(batch_path, content=body_bytes, headers=batch_hdrs)
        assert res_batch.status_code == 200, res_batch.text

        tampered_hdrs = _signed_headers("POST", batch_path, body_bytes)
        tampered_hdrs["Content-Type"] = "application/json"
        tampered_body = json.dumps({"raw_text": "被篡改的家庭信息"}, ensure_ascii=False).encode("utf-8")
        assert client.post(batch_path, content=tampered_body, headers=tampered_hdrs).status_code == 401

        bad_secret_hdrs = _signed_headers("GET", check_path, api_secret="wrong_secret")
        assert client.get(check_path, headers=bad_secret_hdrs).status_code == 401

        admin_hdrs = _signed_headers("GET", "/api/v1/models")
        assert client.get("/api/v1/models", headers=admin_hdrs).status_code == 401
