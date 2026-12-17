"""模型服务端并发槽位探测（llama.cpp `/props`）。

目的：后台的并发上限不应超过模型服务端真实拥有的推理槽位。否则请求会在服务端
内部排队，而 `asyncio.wait_for` 的超时从请求发出时就开始计时，排队时间会把请求
拖过超时阈值，最终静默降级为确定性兜底文案（`FALLBACK_TIMEOUT`）。

把排队前移到本地信号量之后，超时只覆盖真实推理耗时，从而保证：
- 服务端多槽位：并发用满，批量吞吐提升；
- 服务端单槽位：自动收敛为串行，全部请求正常完成，不降级。
"""

from __future__ import annotations

import asyncio
import logging
import re
from time import monotonic
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# OpenAI 兼容接口的操作后缀，探测前需要剥离，还原成服务根地址。
_OPERATION_SUFFIXES = (
    "/chat/completions",
    "/completions",
    "/embeddings",
    "/rerank",
    "/models",
    "/messages",
)

_PROBE_TIMEOUT_SEC = 2.0
_PROBE_CACHE_TTL_SEC = 300.0

# endpoint -> (expire_at, slots)
_CACHE: dict[str, tuple[float, Optional[int]]] = {}
_LOCKS: dict[str, asyncio.Lock] = {}


def clear_cache() -> None:
    """清空探测缓存（测试与模型配置变更时使用）。"""
    _CACHE.clear()
    _LOCKS.clear()


def parse_total_slots(payload: Any) -> Optional[int]:
    """从 llama.cpp `/props` 响应中读取 total_slots；非法值一律返回 None。"""
    if not isinstance(payload, dict):
        return None
    value = payload.get("total_slots")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 1:
        return None
    return value


def _is_probeable(endpoint: str) -> bool:
    """仅探测内网/本机模型服务；公网服务没有 /props，避免无谓的网络开销。"""
    host = (urlsplit(endpoint.strip()).hostname or "").lower()
    if not host:
        return False
    if host in {"localhost", "host.docker.internal"}:
        return True
    try:
        from ipaddress import ip_address

        address = ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def props_url(endpoint: str) -> str:
    """把任意 OpenAI 兼容端点还原为 llama.cpp 的 `/props` 地址。"""
    parts = urlsplit(endpoint.strip())
    path = parts.path.rstrip("/")
    for suffix in _OPERATION_SUFFIXES:
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    path = re.sub(r"/v\d+$", "", path.rstrip("/"))
    return urlunsplit(parts._replace(path=path.rstrip("/") + "/props", query="", fragment=""))


async def detect_server_slots(endpoint: str) -> Optional[int]:
    """探测模型服务端的推理槽位数量；不可探测时返回 None（调用方回退到配置值）。"""
    endpoint = (endpoint or "").strip()
    if not endpoint or not _is_probeable(endpoint):
        return None

    now = monotonic()
    cached = _CACHE.get(endpoint)
    if cached is not None and cached[0] > now:  # 命中未过期缓存直接返回，避免每次请求都做一次网络探测。
        return cached[1]

    lock = _LOCKS.setdefault(endpoint, asyncio.Lock())
    async with lock:  # 同一端点的并发探测在此串行化，防止缓存击穿导致重复请求。
        cached = _CACHE.get(endpoint)
        if cached is not None and cached[0] > monotonic():  # 拿到锁后二次检查缓存，可能已被先到的协程填充。
            return cached[1]

        slots: Optional[int] = None
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=_PROBE_TIMEOUT_SEC, read=_PROBE_TIMEOUT_SEC,
                                      write=_PROBE_TIMEOUT_SEC, pool=_PROBE_TIMEOUT_SEC),
                trust_env=False,  # 槽位探测直连模型端点，不读取系统代理环境变量。
            ) as client:
                response = await client.get(props_url(endpoint))
                if response.status_code == 200:
                    slots = parse_total_slots(response.json())
        except Exception as exc:  # 探测失败按“不可探测”处理，调用方回退到配置的并发值。
            logger.debug("model.slots_probe_skipped endpoint=%s error_type=%s",
                         endpoint, type(exc).__name__)

        _CACHE[endpoint] = (monotonic() + _PROBE_CACHE_TTL_SEC, slots)  # 失败结果同样写入缓存，避免每次调用都白等一个探测超时。
        logger.info("model.slots_detected endpoint=%s slots=%s", endpoint, slots)
        return slots


async def effective_concurrency(role: str, endpoint: str, configured: int) -> int:
    """返回该角色的实际并发上限：配置值与服务端槽位取较小者。"""
    limit = max(1, int(configured))
    if not getattr(settings, "MODEL_SLOT_AUTODETECT", True):
        return limit
    slots = await detect_server_slots(endpoint)
    if not slots:  # 服务端未上报槽位（None/0）时沿用配置值。
        return limit
    return max(1, min(limit, slots))
