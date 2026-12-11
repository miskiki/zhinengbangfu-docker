"""认证、RBAC 角色鉴权与局域网外部接口 HMAC-SHA256 校验模块。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.db.models import (
    ApiClientCredential,
    UserAccount,
    UserAuthSession,
    utc_now,
)
from app.infrastructure.db.session import get_db

AUTH_COOKIE_NAME = "zc_access_token"
EMAIL_ACCOUNT_PATTERN = re.compile(r"^[a-zA-Z0-9._%+-]{1,64}@[a-zA-Z0-9.-]{1,190}\.[a-zA-Z]{2,24}$")
# 剔除易混淆字符（0/O、1/I/L、2/Z、5/S），校验时严格不区分大小写
CAPTCHA_ALPHABET = "346789ABCDEFGHJKMNPQRTUVWXY"
CAPTCHA_TTL_SECONDS = 300

# 内存级登录防爆破滑窗记录、一次性图形验证码缓存与外部接口防重放 Nonce 缓存
_login_failures: dict[str, list[float]] = defaultdict(list)
_captcha_store: dict[str, tuple[str, float]] = {}
_seen_nonces: dict[str, float] = {}


@dataclass
class AuthPrincipal:
    """已认证请求主体，统一描述网页登录用户与外部签名子系统两类调用方身份。"""

    principal_type: str  # "user" | "api_client"
    user_id: Optional[str] = None
    username: str = ""
    display_name: str = ""
    role: str = "user"  # "admin" | "user" | "api_client"
    department: str = ""
    token_id: Optional[str] = None
    client_id: Optional[str] = None
    scopes: list[str] = field(default_factory=list)

    @property
    def is_admin(self) -> bool:
        """判断当前主体是否为管理员账号。"""
        return self.principal_type == "user" and self.role == "admin"


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """将数据库取出的时间统一规范为带 UTC 时区的 datetime，兼容 SQLite 朴素时间戳。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hash_password(password: str) -> str:
    """使用标准库 scrypt 算法配合 16 字节随机盐计算口令哈希，避免明文或弱哈希存储。"""
    salt = secrets.token_bytes(16)
    n, r, p = 16384, 8, 1
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """恒定时间核验明文口令与数据库中的 scrypt 哈希是否匹配。"""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def validate_username(username: str) -> str:
    """校验邮箱格式账号并统一转为小写规范形式，防止非法格式或大小写重复注册。"""
    cleaned = (username or "").strip().lower()
    if not EMAIL_ACCOUNT_PATTERN.match(cleaned) or len(cleaned) > 64:
        raise HTTPException(
            status_code=400,
            detail="账号需使用有效邮箱格式（例如 name@example.com）。",
        )
    return cleaned


def _prune_captchas(now_ts: float) -> None:
    """清理内存缓存中已过期的图形验证码记录。"""
    expired = [cid for cid, (_, exp) in _captcha_store.items() if exp <= now_ts]
    for cid in expired:
        _captcha_store.pop(cid, None)


def _render_captcha_svg(code: str) -> str:
    """生成与知策视觉配色一致的轻量防识别 SVG 图形验证码（不依赖第三方图片库）。"""
    rng = secrets.SystemRandom()
    width, height = 136, 44
    lines = []
    for _ in range(4):
        x1, y1 = rng.randint(0, width // 2), rng.randint(4, height - 4)
        x2, y2 = rng.randint(width // 2, width), rng.randint(4, height - 4)
        stroke = rng.choice(["#9ab3a3", "#b8c4d0", "#7ea18c"])
        lines.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{stroke}" stroke-width="1.2" opacity="0.55" />'
        )
    dots = []
    for _ in range(18):
        cx, cy = rng.randint(4, width - 4), rng.randint(4, height - 4)
        fill = rng.choice(["#7ea18c", "#94a3b8", "#a7b4ac"])
        dots.append(f'<circle cx="{cx}" cy="{cy}" r="1.2" fill="{fill}" opacity="0.45" />')

    glyphs = []
    palette = ["#173a2b", "#1f4a38", "#2c5f49", "#334155"]
    for idx, ch in enumerate(code):
        x = 18 + idx * 29 + rng.randint(-1, 1)
        y = 30 + rng.randint(-2, 2)
        rot = rng.randint(-10, 10)
        color = palette[idx % len(palette)]
        glyphs.append(
            f'<text x="{x}" y="{y}" fill="{color}" font-family="Arial, Helvetica, sans-serif" '
            f'font-size="23" font-weight="700" transform="rotate({rot} {x} {y})">{ch}</text>'
        )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">'
        f'<rect width="100%" height="100%" rx="8" fill="#f1f4f7" />'
        f'{"".join(lines)}{"".join(dots)}{"".join(glyphs)}'
        f"</svg>"
    )


def generate_captcha() -> dict[str, str]:
    """签发一次性 4 位图形验证码并返回 captcha_id 与 data-URI SVG 图片。"""
    now_ts = time.time()
    _prune_captchas(now_ts)
    captcha_id = f"CAP_{secrets.token_hex(12)}"
    code = "".join(secrets.choice(CAPTCHA_ALPHABET) for _ in range(4))
    _captcha_store[captcha_id] = (code, now_ts + CAPTCHA_TTL_SECONDS)
    svg = _render_captcha_svg(code)
    b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return {
        "captcha_id": captcha_id,
        "image_data_url": f"data:image/svg+xml;base64,{b64}",
        "expires_in": str(CAPTCHA_TTL_SECONDS),
    }


def verify_and_consume_captcha(captcha_id: str, captcha_code: str) -> None:
    """一次性核验并销毁图形验证码（忽略大小写），缺失、过期或不匹配时抛出 400。"""
    now_ts = time.time()
    _prune_captchas(now_ts)
    cid = (captcha_id or "").strip()
    code = (captcha_code or "").strip().upper()
    if not cid or not code:
        raise HTTPException(status_code=400, detail="请填写图形验证码。")
    record = _captcha_store.pop(cid, None)
    if record is None:
        raise HTTPException(status_code=400, detail="验证码已过期或失效，请点击图片刷新。")
    expected_code, expires_at = record
    if expires_at <= now_ts or not hmac.compare_digest(expected_code.upper(), code):
        raise HTTPException(status_code=400, detail="验证码输入有误，请刷新后重新输入。")


def validate_password_strength(password: str) -> None:
    """校验口令长度与非空要求，防止弱空口令注册或重置。"""
    if not password or len(password) < 6 or len(password) > 128:
        raise HTTPException(
            status_code=400,
            detail="密码长度须在 6~128 位之间。",
        )


def hash_token(raw_token: str) -> str:
    """计算访问令牌的 SHA-256 摘要，数据库仅保存哈希值不落盘原始令牌。"""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def mask_secret(secret: str) -> str:
    """对外部接口密钥进行首尾脱敏展示，避免管理列表泄露完整密钥。"""
    if not secret:
        return ""
    if len(secret) <= 10:
        return secret[:2] + "****" + secret[-2:]
    return f"{secret[:6]}******{secret[-4:]}"


def check_login_rate_limit(client_ip: str, username: str) -> None:
    """检查同一来源 IP 与用户名的失败登录次数，超过滑窗阈值返回 429 防止暴力破解。"""
    now = time.time()
    window = max(30, int(settings.AUTH_LOGIN_WINDOW_SECONDS))
    max_attempts = max(3, int(settings.AUTH_LOGIN_MAX_ATTEMPTS))
    key = f"{client_ip}:{username.lower()}"
    recent = [ts for ts in _login_failures.get(key, []) if now - ts <= window]
    _login_failures[key] = recent
    if len(recent) >= max_attempts:
        raise HTTPException(
            status_code=429,
            detail="登录尝试过于频繁，请 5 分钟后再试。",
        )


def record_login_failure(client_ip: str, username: str) -> None:
    """记录一次失败登录时间戳，配合滑窗限流防御口令爆破。"""
    key = f"{client_ip}:{username.lower()}"
    _login_failures[key].append(time.time())


def clear_login_failures(client_ip: str, username: str) -> None:
    """登录成功后清空该来源与用户名的失败计数。"""
    _login_failures.pop(f"{client_ip}:{username.lower()}", None)


def clear_security_caches() -> None:
    """清空内存级限流、图形验证码与防重放缓存，供测试环境隔离用例状态使用。"""
    _login_failures.clear()
    _captcha_store.clear()
    _seen_nonces.clear()


async def issue_user_session(
    db: AsyncSession,
    user: UserAccount,
    *,
    client_ip: str = "",
    user_agent: str = "",
) -> tuple[str, UserAuthSession]:
    """为已通过身份核验的用户签发高熵会话令牌并写入 user_auth_session。"""
    raw_token = f"zc_{secrets.token_urlsafe(36)}"
    now = utc_now()
    expires_at = now + timedelta(hours=max(1, int(settings.AUTH_SESSION_TTL_HOURS)))
    session_row = UserAuthSession(
        token_id=f"TOK_{uuid.uuid4().hex[:12].upper()}",
        user_id=user.user_id,
        token_hash=hash_token(raw_token),
        client_ip=(client_ip or "")[:64],
        user_agent=(user_agent or "")[:256],
        revoked=False,
        expires_at=expires_at,
        created_at=now,
    )
    user.last_login_at = now
    db.add(session_row)
    await db.commit()
    return raw_token, session_row


async def revoke_user_sessions(
    db: AsyncSession,
    user_id: str,
    *,
    exclude_token_id: Optional[str] = None,
) -> None:
    """吊销指定用户的全部（或除当前外全部）有效登录令牌，用于禁用账号或修改密码后踢出旧会话。"""
    stmt = (
        update(UserAuthSession)
        .where(UserAuthSession.user_id == user_id, UserAuthSession.revoked == False)  # noqa: E712
        .values(revoked=True)
    )
    if exclude_token_id:
        stmt = stmt.where(UserAuthSession.token_id != exclude_token_id)
    await db.execute(stmt)


def _extract_bearer_or_cookie_token(request: Request) -> Optional[str]:
    """按 Authorization Bearer 优先、HttpOnly Cookie 兜底的顺序提取用户会话令牌。"""
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    cookie_token = (request.cookies.get(AUTH_COOKIE_NAME) or "").strip()
    return cookie_token or None


async def _authenticate_user_token(request: Request, db: AsyncSession) -> Optional[AuthPrincipal]:
    """校验用户访问令牌并返回 AuthPrincipal；无令牌返回 None，令牌失效/过期/账号被禁用抛出 401。"""
    raw_token = _extract_bearer_or_cookie_token(request)
    if not raw_token:
        return None
    token_digest = hash_token(raw_token)
    row = (
        await db.execute(
            select(UserAuthSession, UserAccount)
            .join(UserAccount, UserAuthSession.user_id == UserAccount.user_id)
            .where(UserAuthSession.token_hash == token_digest)
        )
    ).first()
    if not row:
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录。")
    sess, user = row
    exp = _ensure_utc(sess.expires_at)
    if sess.revoked or (exp is not None and exp <= utc_now()):
        raise HTTPException(status_code=401, detail="登录会话已过期或已退出，请重新登录。")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="当前账号已被管理员停用，请联系管理员。")
    return AuthPrincipal(
        principal_type="user",
        user_id=user.user_id,
        username=user.username,
        display_name=user.display_name,
        role=user.role,
        department=user.department or "",
        token_id=sess.token_id,
        scopes=["*"] if user.role == "admin" else ["workspace:use"],
    )


def compute_external_signature(
    *,
    api_secret: str,
    method: str,
    path_with_query: str,
    timestamp: str,
    nonce: str,
    body_bytes: bytes,
) -> str:
    """按统一规范计算外部局域网接口的 HMAC-SHA256 签名，覆盖方法、路径参数、时间戳、Nonce 与请求体摘要。"""
    body_sha256 = hashlib.sha256(body_bytes or b"").hexdigest()
    canonical = f"{method.upper()}\n{path_with_query}\n{timestamp}\n{nonce}\n{body_sha256}"
    return hmac.new(
        api_secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _prune_and_record_nonce(api_key: str, nonce: str, now_ts: float, ttl_sec: float) -> bool:
    """校验 Nonce 是否已在有效窗口内使用过；未见过则记录并返回 True，重复则返回 False。"""
    expired = [k for k, exp in _seen_nonces.items() if exp <= now_ts]
    for k in expired:
        _seen_nonces.pop(k, None)
    cache_key = f"{api_key}:{nonce}"
    if cache_key in _seen_nonces:
        return False
    _seen_nonces[cache_key] = now_ts + ttl_sec
    return True


async def _authenticate_external_hmac(
    request: Request,
    db: AsyncSession,
    *,
    required_scope: str,
) -> Optional[AuthPrincipal]:
    """校验外部子系统携带的 X-API-Key / X-Timestamp / X-Nonce / X-Signature 局域网签名链。"""
    api_key = (request.headers.get("x-api-key") or "").strip()
    if not api_key:
        return None

    ts_raw = (request.headers.get("x-timestamp") or "").strip()
    nonce = (request.headers.get("x-nonce") or "").strip()
    signature = (request.headers.get("x-signature") or "").strip().lower()
    if not ts_raw or not nonce or not signature:
        raise HTTPException(
            status_code=401,
            detail="外部接口缺少完整签名校验头（需提供 X-API-Key、X-Timestamp、X-Nonce、X-Signature）。",
        )
    if len(nonce) < 8 or len(nonce) > 64:
        raise HTTPException(status_code=401, detail="X-Nonce 长度须在 8~64 位之间。")
    try:
        ts_val = int(ts_raw)
    except ValueError:
        raise HTTPException(status_code=401, detail="X-Timestamp 必须为秒级 Unix 时间戳。")

    max_skew = max(30, int(settings.EXTERNAL_API_MAX_SKEW_SECONDS))
    now_ts = time.time()
    if abs(now_ts - ts_val) > max_skew:
        raise HTTPException(
            status_code=401,
            detail=f"请求时间戳超出允许偏差范围（±{max_skew} 秒），已拦截疑似过期或重放请求。",
        )

    client = (
        await db.execute(
            select(ApiClientCredential).where(ApiClientCredential.api_key == api_key)
        )
    ).scalar_one_or_none()
    if not client or not client.is_active:
        raise HTTPException(status_code=401, detail="外部接口 API Key 无效或已停用。")

    scopes = list(client.scopes or [])
    if required_scope and required_scope not in scopes and "*" not in scopes:
        raise HTTPException(status_code=403, detail="当前外部接口凭证未授权访问该接口。")

    body_bytes = await request.body()
    path_with_query = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    expected_sig = compute_external_signature(
        api_secret=client.api_secret,
        method=request.method,
        path_with_query=path_with_query,
        timestamp=ts_raw,
        nonce=nonce,
        body_bytes=body_bytes,
    )
    if not hmac.compare_digest(expected_sig, signature):
        raise HTTPException(status_code=401, detail="外部接口签名校验失败，请求可能被篡改或密钥不匹配。")

    if not _prune_and_record_nonce(api_key, nonce, now_ts, ttl_sec=float(max_skew * 2)):
        raise HTTPException(status_code=401, detail="检测到重复请求 Nonce，已拦截重放攻击。")

    client.last_used_at = utc_now()
    await db.commit()
    return AuthPrincipal(
        principal_type="api_client",
        user_id=None,
        username=client.api_key,
        display_name=client.name,
        role="api_client",
        client_id=client.client_id,
        scopes=scopes,
    )


async def require_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> AuthPrincipal:
    """FastAPI 依赖：要求请求来自已登录且启用的普通账号或管理员账号。"""
    principal = await _authenticate_user_token(request, db)
    if principal is None:
        raise HTTPException(status_code=401, detail="请先登录系统后再执行该操作。")
    return principal


async def require_admin(
    current_user: AuthPrincipal = Depends(require_user),
) -> AuthPrincipal:
    """FastAPI 依赖：要求当前登录主体必须为管理员（admin），普通账号返回 403。"""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="权限不足：仅管理员可执行系统设置与管理操作。")
    return current_user


def require_user_or_api_client(required_scope: str) -> Callable:
    """依赖工厂：允许网页登录用户或通过局域网 HMAC-SHA256 签名的外部子系统访问。"""

    async def _dependency(
        request: Request,
        db: AsyncSession = Depends(get_db),
    ) -> AuthPrincipal:
        """优先校验外部接口签名头，其次校验用户登录令牌，均缺失时返回 401。"""
        if (request.headers.get("x-api-key") or "").strip():
            ext_principal = await _authenticate_external_hmac(
                request, db, required_scope=required_scope
            )
            if ext_principal is not None:
                return ext_principal
        user_principal = await _authenticate_user_token(request, db)
        if user_principal is not None:
            return user_principal
        raise HTTPException(
            status_code=401,
            detail="未提供有效登录令牌或外部接口签名校验头（X-API-Key / X-Signature）。",
        )

    return _dependency


# 复用的作用域依赖单例，便于路由声明与单元测试显式引用
require_batch_caller = require_user_or_api_client("batch:recommend")
require_policy_read_caller = require_user_or_api_client("policy:read")


def serialize_user_account(user: UserAccount, *, conversation_count: int = 0) -> dict:
    """序列化用户账号公开档案，严禁输出口令哈希等敏感字段。"""
    return {
        "user_id": user.user_id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "department": user.department or "",
        "is_active": bool(user.is_active),
        "conversation_count": int(conversation_count),
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }
