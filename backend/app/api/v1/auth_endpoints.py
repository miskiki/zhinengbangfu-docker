"""账号认证、个人安全设置、管理员用户管理及外部接口凭证管理 API 路由。"""

from __future__ import annotations

import asyncio
import secrets
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.db.models import (
    ApiClientCredential,
    Conversation,
    UserAccount,
    UserAuthSession,
    utc_now,
)
from app.infrastructure.db.session import get_db
from app.infrastructure.security.auth import (
    AUTH_COOKIE_NAME,
    AuthPrincipal,
    check_login_rate_limit,
    clear_login_failures,
    generate_captcha,
    hash_password,
    issue_user_session,
    mask_secret,
    record_login_failure,
    require_admin,
    require_batch_caller,
    require_user,
    revoke_user_sessions,
    serialize_user_account,
    validate_password_strength,
    validate_username,
    verify_and_consume_captcha,
    verify_password,
)

auth_router = APIRouter(prefix="/api/v1", tags=["Auth & RBAC"])
# 保护首次注册自动成为默认本地管理员的并发判空临界区，防止并发注册产生多个管理员
_initial_admin_register_lock = asyncio.Lock()


class LoginRequest(BaseModel):
    """邮箱账号登录请求载荷，需附带一次性图形验证码。"""

    account: Optional[str] = Field(default=None, max_length=64)
    username: Optional[str] = Field(default=None, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)
    captcha_id: str = Field(..., min_length=1, max_length=64)
    captcha_code: str = Field(..., min_length=1, max_length=16)


class RegisterRequest(BaseModel):
    """邮箱账号自助注册请求载荷（系统首个新注册账号自动设为默认本地管理员，其余固定为普通账号 user）。"""

    account: Optional[str] = Field(default=None, max_length=64)
    username: Optional[str] = Field(default=None, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)
    display_name: str = Field(default="", max_length=64)
    department: str = Field(default="", max_length=128)
    captcha_id: str = Field(..., min_length=1, max_length=64)
    captcha_code: str = Field(..., min_length=1, max_length=16)


class ChangePasswordRequest(BaseModel):
    """当前登录用户修改自身口令请求载荷。"""

    old_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)


class AdminCreateUserRequest(BaseModel):
    """管理员创建系统账号请求载荷，账号采用邮箱格式，支持指定普通账号或管理员角色。"""

    username: str = Field(..., min_length=5, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)
    display_name: str = Field(..., min_length=1, max_length=64)
    role: str = Field(default="user")
    department: str = Field(default="", max_length=128)
    is_active: bool = Field(default=True)


class AdminUpdateUserRequest(BaseModel):
    """管理员更新账号状态、角色、姓名、部门或重置口令请求载荷。"""

    display_name: Optional[str] = Field(default=None, max_length=64)
    department: Optional[str] = Field(default=None, max_length=128)
    role: Optional[str] = Field(default=None)
    is_active: Optional[bool] = Field(default=None)
    new_password: Optional[str] = Field(default=None, max_length=128)


class AdminCreateApiClientRequest(BaseModel):
    """管理员创建外部子系统接口凭证请求载荷。"""

    name: str = Field(..., min_length=1, max_length=128)
    scopes: list[str] = Field(default_factory=lambda: ["batch:recommend", "policy:read"])


class AdminUpdateApiClientRequest(BaseModel):
    """管理员更新外部接口凭证名称、启停状态或授权范围请求载荷。"""

    name: Optional[str] = Field(default=None, max_length=128)
    is_active: Optional[bool] = Field(default=None)
    scopes: Optional[list[str]] = Field(default=None)


def _client_ip(request: Request) -> str:
    """提取请求来源 IP，用于登录限流与会话审计记录。"""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _set_auth_cookie(response: Response, raw_token: str) -> None:
    """写入 HttpOnly 会话 Cookie，兼顾浏览器直接下载文件时的鉴权体验。"""
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=raw_token,
        max_age=max(3600, int(settings.AUTH_SESSION_TTL_HOURS) * 3600),
        httponly=True,
        samesite="lax",
        path="/",
    )


def _serialize_me(user: UserAccount) -> dict:
    """组装当前登录用户的身份与权限声明供前端做角色视图控制。"""
    is_admin = user.role == "admin"
    return {
        "user_id": user.user_id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "department": user.department or "",
        "is_active": bool(user.is_active),
        "permissions": {
            "can_manage_models": is_admin,
            "can_manage_users": is_admin,
            "can_manage_api_clients": is_admin,
            "can_import_policies": is_admin,
            "can_review_policies": is_admin,
        },
    }


@auth_router.get("/auth/bootstrap-status")
async def get_auth_bootstrap_status(db: AsyncSession = Depends(get_db)):
    """查询系统是否处于新部署初始化阶段（尚无任何注册账号时，首个注册账号将自动成为默认本地管理员）。"""
    total_users = int(
        (await db.execute(select(func.count(UserAccount.user_id)))).scalar_one() or 0
    )
    return {
        "has_users": total_users > 0,
        "needs_initial_admin": total_users == 0,
    }


@auth_router.get("/auth/captcha")
async def get_auth_captcha():
    """生成登录/注册用的一次性图形验证码图片与校验标识。"""
    return generate_captcha()


@auth_router.post("/auth/login")
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """核验图形验证码、邮箱账号与口令并签发访问令牌与 HttpOnly Cookie。"""
    verify_and_consume_captcha(body.captcha_id, body.captcha_code)
    raw_account = body.account or body.username or ""
    username = validate_username(raw_account)
    ip = _client_ip(request)
    check_login_rate_limit(ip, username)

    user = (
        await db.execute(select(UserAccount).where(UserAccount.username == username))
    ).scalar_one_or_none()
    if user is None or not verify_password(body.password, user.password_hash):
        record_login_failure(ip, username)
        raise HTTPException(status_code=401, detail="账号或密码错误。")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="该账号已被管理员停用，请联系管理员。")

    clear_login_failures(ip, username)
    raw_token, sess = await issue_user_session(
        db,
        user,
        client_ip=ip,
        user_agent=request.headers.get("user-agent", ""),
    )
    _set_auth_cookie(response, raw_token)
    return {
        "access_token": raw_token,
        "token_type": "bearer",
        "expires_at": sess.expires_at.isoformat(),
        "user": _serialize_me(user),
    }


@auth_router.post("/auth/register", status_code=201)
async def register(
    body: RegisterRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """自助注册邮箱账号：当系统中尚无任何账号（新机器首次部署）时，首个注册账号自动设为默认本地管理员（admin），后续账号严格锁定为普通账号（user）。"""
    verify_and_consume_captcha(body.captcha_id, body.captcha_code)
    username = validate_username(body.account or body.username or "")
    validate_password_strength(body.password)
    display_name = (body.display_name or "").strip() or username.split("@", 1)[0]

    async with _initial_admin_register_lock:
        exists = (
            await db.execute(select(UserAccount).where(UserAccount.username == username))
        ).scalar_one_or_none()
        if exists is not None:
            raise HTTPException(status_code=409, detail="该邮箱账号已注册，请直接登录或更换邮箱。")

        total_users = int(
            (await db.execute(select(func.count(UserAccount.user_id)))).scalar_one() or 0
        )
        is_initial_admin = total_users == 0
        assigned_role = "admin" if is_initial_admin else "user"
        department = (body.department or "").strip() or ("系统管理组" if is_initial_admin else "")

        user = UserAccount(
            user_id=f"USR_{uuid.uuid4().hex[:12].upper()}",
            username=username,
            display_name=display_name,
            role=assigned_role,  # 仅新部署首个注册账号自动成为默认本地管理员，其余严禁越权提权
            password_hash=hash_password(body.password),
            department=department,
            is_active=True,
        )
        db.add(user)
        await db.flush()
        if is_initial_admin:
            # 首个本地管理员自动接管初始化阶段尚未归属用户的历史会话与默认外部凭证创建人
            await db.execute(
                update(Conversation)
                .where(Conversation.owner_user_id.is_(None))
                .values(owner_user_id=user.user_id)
            )
            await db.execute(
                update(ApiClientCredential)
                .where(ApiClientCredential.created_by == "SYSTEM_BOOTSTRAP")
                .values(created_by=user.user_id)
            )
        await db.commit()

    raw_token, sess = await issue_user_session(
        db,
        user,
        client_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )
    _set_auth_cookie(response, raw_token)
    return {
        "access_token": raw_token,
        "token_type": "bearer",
        "expires_at": sess.expires_at.isoformat(),
        "is_initial_admin": is_initial_admin,
        "user": _serialize_me(user),
    }


@auth_router.get("/auth/me")
async def get_current_profile(
    current_user: AuthPrincipal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """获取当前登录账号信息与前端菜单权限标识。"""
    user = (
        await db.execute(select(UserAccount).where(UserAccount.user_id == current_user.user_id))
    ).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="用户不存在或已删除。")
    return {"user": _serialize_me(user)}


@auth_router.post("/auth/logout")
async def logout(
    response: Response,
    current_user: AuthPrincipal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """退出登录：即时吊销当前令牌并清除浏览器认证 Cookie。"""
    if current_user.token_id:
        sess = (
            await db.execute(
                select(UserAuthSession).where(UserAuthSession.token_id == current_user.token_id)
            )
        ).scalar_one_or_none()
        if sess is not None:
            sess.revoked = True
            await db.commit()
    response.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
    return {"ok": True}


@auth_router.put("/auth/password")
async def change_own_password(
    body: ChangePasswordRequest,
    current_user: AuthPrincipal = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """修改当前登录用户的登录密码，并吊销其他终端的旧登录会话。"""
    validate_password_strength(body.new_password)
    user = (
        await db.execute(select(UserAccount).where(UserAccount.user_id == current_user.user_id))
    ).scalar_one_or_none()
    if not user or not verify_password(body.old_password, user.password_hash):
        raise HTTPException(status_code=400, detail="原密码验证失败，请核对后重试。")
    user.password_hash = hash_password(body.new_password)
    user.updated_at = utc_now()
    await revoke_user_sessions(db, user.user_id, exclude_token_id=current_user.token_id)
    await db.commit()
    return {"ok": True, "message": "密码已修改，其他设备会话已自动下线。"}


@auth_router.get("/admin/users")
async def admin_list_users(
    _admin: AuthPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员查看全部用户账号清单及其名下会话数量统计。"""
    users = (
        await db.execute(select(UserAccount).order_by(desc(UserAccount.role), UserAccount.created_at.asc()))
    ).scalars().all()
    conv_counts_rows = (
        await db.execute(
            select(Conversation.owner_user_id, func.count(Conversation.session_id))
            .where(Conversation.owner_user_id.is_not(None))
            .group_by(Conversation.owner_user_id)
        )
    ).all()
    conv_count_map = {uid: int(cnt or 0) for uid, cnt in conv_counts_rows}
    return {
        "items": [
            serialize_user_account(u, conversation_count=conv_count_map.get(u.user_id, 0))
            for u in users
        ]
    }


@auth_router.post("/admin/users", status_code=201)
async def admin_create_user(
    body: AdminCreateUserRequest,
    _admin: AuthPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员新建系统账号，可指定为普通账号（user）或管理员（admin）。"""
    username = validate_username(body.username)
    validate_password_strength(body.password)
    role = (body.role or "user").strip().lower()
    if role not in ("user", "admin"):
        raise HTTPException(status_code=400, detail="账号角色仅支持 user（普通账号）或 admin（管理员）。")

    exists = (
        await db.execute(select(UserAccount).where(UserAccount.username == username))
    ).scalar_one_or_none()
    if exists is not None:
        raise HTTPException(status_code=409, detail="该用户名已存在。")

    user = UserAccount(
        user_id=f"USR_{uuid.uuid4().hex[:12].upper()}",
        username=username,
        display_name=(body.display_name or username).strip(),
        role=role,
        password_hash=hash_password(body.password),
        department=(body.department or "").strip(),
        is_active=bool(body.is_active),
    )
    db.add(user)
    await db.commit()
    return {"user": serialize_user_account(user)}


async def _count_active_admins(db: AsyncSession, *, exclude_user_id: Optional[str] = None) -> int:
    """统计除指定用户外仍处于启用状态的管理员人数，避免系统失去最后一个管理员。"""
    stmt = select(func.count(UserAccount.user_id)).where(
        UserAccount.role == "admin",
        UserAccount.is_active == True,  # noqa: E712
    )
    if exclude_user_id:
        stmt = stmt.where(UserAccount.user_id != exclude_user_id)
    return int((await db.execute(stmt)).scalar() or 0)


@auth_router.patch("/admin/users/{user_id}")
async def admin_update_user(
    user_id: str,
    body: AdminUpdateUserRequest,
    admin: AuthPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员调整目标账号的角色、启停状态、基础信息或重置登录密码。"""
    user = (
        await db.execute(select(UserAccount).where(UserAccount.user_id == user_id))
    ).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="目标账号不存在。")

    if body.role is not None:
        new_role = body.role.strip().lower()
        if new_role not in ("user", "admin"):
            raise HTTPException(status_code=400, detail="角色仅支持 user 或 admin。")
        if user.user_id == admin.user_id and new_role != "admin":
            raise HTTPException(status_code=400, detail="不能将当前正在使用的管理员账号降级为普通账号。")
        if user.role == "admin" and new_role != "admin":
            if await _count_active_admins(db, exclude_user_id=user.user_id) < 1:
                raise HTTPException(status_code=400, detail="系统至少需要保留一名启用中的管理员账号。")
        user.role = new_role

    if body.is_active is not None:
        if user.user_id == admin.user_id and not body.is_active:
            raise HTTPException(status_code=400, detail="不能停用当前正在登录的管理员账号。")
        if user.role == "admin" and not body.is_active:
            if await _count_active_admins(db, exclude_user_id=user.user_id) < 1:
                raise HTTPException(status_code=400, detail="系统至少需要保留一名启用中的管理员账号。")
        user.is_active = bool(body.is_active)
        if not user.is_active:
            await revoke_user_sessions(db, user.user_id)

    if body.display_name is not None and body.display_name.strip():
        user.display_name = body.display_name.strip()
    if body.department is not None:
        user.department = body.department.strip()

    if body.new_password:
        validate_password_strength(body.new_password)
        user.password_hash = hash_password(body.new_password)
        await revoke_user_sessions(db, user.user_id)

    user.updated_at = utc_now()
    await db.commit()
    return {"user": serialize_user_account(user)}


@auth_router.delete("/admin/users/{user_id}")
async def admin_delete_user(
    user_id: str,
    admin: AuthPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员删除账号并清理其登录会话及私有对话数据。"""
    if user_id == admin.user_id:
        raise HTTPException(status_code=400, detail="不能删除当前正在登录的账号。")
    user = (
        await db.execute(select(UserAccount).where(UserAccount.user_id == user_id))
    ).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="目标账号不存在。")
    if user.role == "admin" and await _count_active_admins(db, exclude_user_id=user.user_id) < 1:
        raise HTTPException(status_code=400, detail="系统至少需要保留一名管理员账号。")

    # 同步清理该账号名下的私有会话，避免残留孤儿记录
    owned_convs = (
        await db.execute(select(Conversation).where(Conversation.owner_user_id == user.user_id))
    ).scalars().all()
    for conv in owned_convs:
        await db.delete(conv)

    await db.delete(user)
    await db.commit()
    return {"ok": True, "deleted_user_id": user_id}


def _serialize_api_client(client: ApiClientCredential, *, include_plain_secret: bool = False) -> dict:
    """序列化外部接口接入凭证，默认仅展示脱敏密钥，新建或轮换时可一次性返回明文密钥。"""
    data = {
        "client_id": client.client_id,
        "name": client.name,
        "api_key": client.api_key,
        "api_secret_masked": mask_secret(client.api_secret),
        "scopes": list(client.scopes or []),
        "is_active": bool(client.is_active),
        "last_used_at": client.last_used_at.isoformat() if client.last_used_at else None,
        "created_at": client.created_at.isoformat() if client.created_at else None,
    }
    if include_plain_secret:
        data["api_secret"] = client.api_secret
    return data


@auth_router.get("/admin/api-clients")
async def admin_list_api_clients(
    _admin: AuthPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员查看所有外部子系统 API Key 凭证与使用状态。"""
    rows = (
        await db.execute(select(ApiClientCredential).order_by(ApiClientCredential.created_at.asc()))
    ).scalars().all()
    return {
        "items": [_serialize_api_client(c) for c in rows],
        "signature_spec": {
            "headers": ["X-API-Key", "X-Timestamp", "X-Nonce", "X-Signature"],
            "algorithm": "HMAC-SHA256",
            "canonical_format": "METHOD\\nPATH_WITH_QUERY\\nTIMESTAMP\\nNONCE\\nSHA256_HEX(BODY)",
            "max_skew_seconds": settings.EXTERNAL_API_MAX_SKEW_SECONDS,
        },
    }


@auth_router.post("/admin/api-clients", status_code=201)
async def admin_create_api_client(
    body: AdminCreateApiClientRequest,
    admin: AuthPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员新建外部子系统接入凭证，创建后一次性返回明文 API Secret。"""
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="请填写接入系统名称。")
    allowed_scopes = {"batch:recommend", "policy:read"}
    scopes = [s for s in (body.scopes or []) if s in allowed_scopes] or ["batch:recommend", "policy:read"]

    client = ApiClientCredential(
        client_id=f"CLI_{uuid.uuid4().hex[:12].upper()}",
        name=name,
        api_key=f"ak_{secrets.token_hex(12)}",
        api_secret=f"sk_{secrets.token_hex(24)}",
        scopes=scopes,
        is_active=True,
        created_by=admin.user_id,
    )
    db.add(client)
    await db.commit()
    return {"client": _serialize_api_client(client, include_plain_secret=True)}


@auth_router.post("/admin/api-clients/{client_id}/rotate")
async def admin_rotate_api_client_secret(
    client_id: str,
    _admin: AuthPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员轮换指定外部凭证的 API Secret，旧密钥立即失效。"""
    client = (
        await db.execute(select(ApiClientCredential).where(ApiClientCredential.client_id == client_id))
    ).scalar_one_or_none()
    if not client:
        raise HTTPException(status_code=404, detail="外部接口凭证不存在。")
    client.api_secret = f"sk_{secrets.token_hex(24)}"
    await db.commit()
    return {"client": _serialize_api_client(client, include_plain_secret=True)}


@auth_router.patch("/admin/api-clients/{client_id}")
async def admin_update_api_client(
    client_id: str,
    body: AdminUpdateApiClientRequest,
    _admin: AuthPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员启停或修改外部子系统接入凭证配置。"""
    client = (
        await db.execute(select(ApiClientCredential).where(ApiClientCredential.client_id == client_id))
    ).scalar_one_or_none()
    if not client:
        raise HTTPException(status_code=404, detail="外部接口凭证不存在。")
    if body.name is not None and body.name.strip():
        client.name = body.name.strip()
    if body.is_active is not None:
        client.is_active = bool(body.is_active)
    if body.scopes is not None:
        allowed_scopes = {"batch:recommend", "policy:read"}
        valid = [s for s in body.scopes if s in allowed_scopes]
        if valid:
            client.scopes = valid
    await db.commit()
    return {"client": _serialize_api_client(client)}


@auth_router.delete("/admin/api-clients/{client_id}")
async def admin_delete_api_client(
    client_id: str,
    _admin: AuthPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员删除指定的外部子系统凭证。"""
    client = (
        await db.execute(select(ApiClientCredential).where(ApiClientCredential.client_id == client_id))
    ).scalar_one_or_none()
    if not client:
        raise HTTPException(status_code=404, detail="外部接口凭证不存在。")
    await db.delete(client)
    await db.commit()
    return {"ok": True, "deleted_client_id": client_id}


@auth_router.get("/external/auth-check")
async def external_auth_check(
    principal: AuthPrincipal = Depends(require_batch_caller),
):
    """供外部测试子系统（如 batch-api-console）一键验证 HMAC-SHA256 签名与凭证是否有效。"""
    return {
        "ok": True,
        "auth_mode": principal.principal_type,
        "client_name": principal.display_name,
        "scopes": principal.scopes,
    }
