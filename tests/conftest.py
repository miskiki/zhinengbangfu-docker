"""测试公共夹具：为存量业务回归测试提供默认测试管理员上下文，同时保留 strict_auth 全链路真实鉴权模式。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def pytest_configure(config: pytest.Config) -> None:
    """注册 strict_auth 自定义标记，用于标识启用真实严格鉴权的安全测试。"""
    config.addinivalue_line(
        "markers",
        "strict_auth: 不覆盖 FastAPI 认证依赖，完整测试未认证 401、RBAC 403、会话隔离与 HMAC 签名。",
    )


@pytest.fixture(autouse=True)
def _default_auth_for_legacy_tests(request: pytest.FixtureRequest):
    """非 strict_auth 用例默认注入测试管理员主体，避免改动数百条既有业务管线回归测试。"""
    from app.infrastructure.security.auth import (
        AuthPrincipal,
        clear_security_caches,
        require_admin,
        require_batch_caller,
        require_policy_read_caller,
        require_user,
    )
    from app.main import app

    clear_security_caches()
    if request.node.get_closest_marker("strict_auth"):
        app.dependency_overrides.clear()
        yield
        app.dependency_overrides.clear()
        clear_security_caches()
        return

    test_admin = AuthPrincipal(
        principal_type="user",
        user_id="USR_ADMIN_DEFAULT",
        username="admin",
        display_name="系统管理员",
        role="admin",
        department="系统管理组",
        token_id="TOK_PYTEST_DEFAULT",
        scopes=["*"],
    )

    async def _fake_admin() -> AuthPrincipal:
        """测试夹具替身：返回默认管理员主体。"""
        return test_admin

    app.dependency_overrides[require_user] = _fake_admin
    app.dependency_overrides[require_admin] = _fake_admin
    app.dependency_overrides[require_batch_caller] = _fake_admin
    app.dependency_overrides[require_policy_read_caller] = _fake_admin
    try:
        yield
    finally:
        app.dependency_overrides.pop(require_user, None)
        app.dependency_overrides.pop(require_admin, None)
        app.dependency_overrides.pop(require_batch_caller, None)
        app.dependency_overrides.pop(require_policy_read_caller, None)
        clear_security_caches()


@pytest.fixture(autouse=True)
def _clear_inprocess_llm_caches():
    """隔离相邻单元测试之间的进程内 LLM TTL 缓存，避免上一用例的替身结果污染下一用例。"""
    from app.domain.conversation.llm_extractor import _EXTRACT_CACHE
    from app.domain.matching.attribution import _ATTRIBUTION_CACHE
    from app.domain.matching.clause_verifier import _CLAUSE_CACHE
    from app.domain.matching.policy_fit_judge import _FIT_CACHE

    for cache in (_EXTRACT_CACHE, _FIT_CACHE, _CLAUSE_CACHE, _ATTRIBUTION_CACHE):
        cache.clear()
    try:
        yield
    finally:
        for cache in (_EXTRACT_CACHE, _FIT_CACHE, _CLAUSE_CACHE, _ATTRIBUTION_CACHE):
            cache.clear()

