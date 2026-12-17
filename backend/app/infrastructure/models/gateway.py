"""模型网关：统一封装对话、嵌入与重排三类模型的 HTTP 调用，并负责模型 ID 自动发现、共享连接池、离线冷却与降级状态维护。"""

import asyncio
from contextvars import ContextVar
import logging
import math
import time
from typing import Any, Optional
from weakref import WeakKeyDictionary
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db.models import ModelProfile
from app.domain.policy.parser import compute_local_feature_vector
from app.config import settings
from app.infrastructure.models.protocols import (
    ModelConfigurationError, chat_probe_request, chat_protocol, chat_request, operation_url,
    probe_response_text, record_error, record_success, request_headers, response_text,
    stream_text, timeout_seconds,
)

logger = logging.getLogger(__name__)
PRELOADED_PROFILES: ContextVar[Optional[dict[str, Any]]] = ContextVar("PRELOADED_PROFILES", default=None)
_ORIGINAL_ASYNC_CLIENT = httpx.AsyncClient
_MODEL_ID_CACHE: dict[tuple[str, str], str] = {}
_RERANK_COMPLETIONS_ENDPOINTS: set[tuple[str, str]] = set()
_RERANK_PROBE_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str], asyncio.Lock]] = WeakKeyDictionary()
_OFFLINE_COOLDOWN: dict[tuple[str, str], float] = {}
_OFFLINE_COOLDOWN_SEC = 15.0


class _BorrowedAsyncClient:
    """Async context wrapper around a pooled AsyncClient that avoids tearing down keep-alive sockets.

    中文说明：借用共享客户端但不负责关闭，避免每次调用都重建连接。
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        """保存被借用的共享客户端引用。"""
        self._client = client

    async def __aenter__(self) -> httpx.AsyncClient:
        """进入异步上下文时直接返回共享客户端，不做额外初始化。"""
        return self._client

    async def __aexit__(self, exc_type, exc, tb) -> None:
        """退出时不关闭共享客户端，保留 keep-alive 连接供后续请求复用。"""
        return None


class _LoopHttpClientPool:
    """Maintain one shared keep-alive httpx.AsyncClient per active asyncio event loop.

    中文说明：每个事件循环复用一个 keep-alive 客户端，降低握手开销。
    """

    def __init__(self) -> None:
        """初始化按事件循环索引的客户端表（弱引用，循环回收后自动释放）。"""
        self._clients: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = WeakKeyDictionary()

    def get(self) -> Optional[httpx.AsyncClient]:
        """取当前事件循环的共享客户端；无运行中的事件循环或客户端已关闭时新建一个。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        client = self._clients.get(loop)
        if client is None or client.is_closed:  # 客户端已被关闭时重新创建，避免复用失效连接。
            client = _ORIGINAL_ASYNC_CLIENT(
                timeout=httpx.Timeout(connect=2.0, read=60.0, write=10.0, pool=2.0),
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
                event_hooks={"request": [_route_local_model]},
                trust_env=False,  # 模型服务为本机/局域网直连，禁止读取系统 http_proxy/HTTP_PROXY，避免失效代理导致 ConnectError 无法建立连接。
            )
            self._clients[loop] = client
        return client


_HTTP_CLIENT_POOL = _LoopHttpClientPool()


async def _route_local_model(request: httpx.Request) -> None:
    """httpx 请求钩子：改写本地回环地址，并禁用 keep-alive 连接复用。

    部分 llama.cpp 版本（如 b12847）的 HTTP server 在复用同一条 keep-alive 连接
    连续处理 POST 请求时，会把后续请求错误路由到静态文件处理器，返回 404
    File Not Found，表现为模型"无此模型 / 异常"的间歇性故障（200 与 404 交替）。
    统一附加 Connection: close 强制每次新建连接，规避该问题；模型调用本身为秒级，
    新建 TCP 连接的开销可忽略。所有模型请求客户端均注册了本钩子，故一处生效、全局覆盖。
    """
    request.headers["Connection"] = "close"
    host = settings.MODEL_LOOPBACK_HOST
    if host and request.url.scheme == "http" and request.url.host == "127.0.0.1":  # 只改写本机 127.0.0.1 的 http 请求，便于容器内访问宿主模型服务。
        request.url = request.url.copy_with(host=host)
        request.headers["Host"] = request.url.netloc.decode("ascii")


def embedding_index_key(profile: ModelProfile) -> str:
    """返回嵌入索引键（配置 ID + 索引修订号），用于区分不同向量空间。"""
    return f"{profile.profile_id}:{(profile.capability_json or {}).get('index_revision', 0)}"


class ModelGateway:
    """统一对话、嵌入和重排模型调用。"""

    @staticmethod
    def _client(timeout: httpx.Timeout | float):
        """返回带本地路由钩子的 httpx 客户端；测试替换过 AsyncClient 时直接新建，不共用连接池。"""
        if httpx.AsyncClient is not _ORIGINAL_ASYNC_CLIENT:  # 测试替换过 AsyncClient 时不能走连接池，否则 mock 不会生效。
            return httpx.AsyncClient(timeout=timeout, event_hooks={"request": [_route_local_model]}, trust_env=False)
        pooled = _HTTP_CLIENT_POOL.get()
        if pooled is not None:
            return _BorrowedAsyncClient(pooled)
        # trust_env=False：模型调用固定走配置端点直连，不继承 HTTP_PROXY/HTTPS_PROXY（失效或无关代理会直接 ConnectError）。
        return _ORIGINAL_ASYNC_CLIENT(timeout=timeout, event_hooks={"request": [_route_local_model]}, trust_env=False)

    @staticmethod
    def _url(endpoint: str, operation: str) -> str:
        """拼接模型操作 URL（委托给 protocols.operation_url）。"""
        return operation_url(endpoint, operation)

    @staticmethod
    async def _infer(client, url, role, payload, profile=None, *, timeout_sec: float = 12.0):
        """发送一次模型 HTTP 请求并返回解析后的 JSON；失败时记录日志后原样抛出。"""
        started = time.perf_counter()
        logger.info("model.inference_started role=%s", role)
        try:
            headers = request_headers(profile, role, settings)
            req_timeout = httpx.Timeout(
                connect=5.0 if role == "chat" else 0.45,  # 嵌入/重排的连接超时更短，避免非关键链路拖慢整体响应。
                read=timeout_sec,
                write=5.0,
                pool=2.0,
            )
            response = await asyncio.wait_for(
                client.post(url, json=payload, headers=headers, timeout=req_timeout),
                timeout=timeout_sec,
            )
            if not response.is_success:  # 非 2xx 先记日志再抛异常，便于定位服务端返回码。
                logger.warning("model.inference_failed role=%s status=%d duration_ms=%.0f",
                               role, response.status_code, (time.perf_counter() - started) * 1000)
                response.raise_for_status()
            result = response.json()
            logger.info("model.inference_completed role=%s duration_ms=%.0f",
                        role, (time.perf_counter() - started) * 1000)
            return result
        except Exception as exc:
            logger.warning("model.inference_error role=%s error_type=%s duration_ms=%.0f",
                           role, type(exc).__name__, (time.perf_counter() - started) * 1000)
            raise

    @classmethod
    async def get_profiles(cls, db: Optional[AsyncSession]) -> dict[str, ModelProfile]:
        """读取各角色启用中的模型配置；优先复用调度器预加载到上下文变量里的配置。"""
        preloaded = PRELOADED_PROFILES.get()
        if preloaded is not None:  # 调度器已预加载配置时直接复用，避免重复查库。
            return preloaded
        if db is None:
            return {}
        res = await db.execute(select(ModelProfile))
        return {p.role: p for p in res.scalars().all() if (p.capability_json or {}).get("active", True)}

    @classmethod
    async def _discover_model_id(
        cls, client: httpx.AsyncClient, base_url: str, current_name: str, profile=None
    ) -> str:
        """向 /v1/models 或 /models 或 /info 自动探测远端已加载的模型名称"""
        if current_name and current_name != "auto" and "待接入" not in current_name:  # 已有明确模型名时无需再探测远端模型列表。
            return current_name
        if profile and chat_protocol(profile) == "anthropic":
            raise ModelConfigurationError("Anthropic requires an explicit model ID")
        base = base_url.strip().rstrip("/")
        if base.endswith("/chat/completions"):
            base = base[:-len("/chat/completions")]
        cache_key = (base, current_name or "auto")
        if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and cache_key in _MODEL_ID_CACHE:  # 只在真实客户端下使用缓存，避免测试替身之间串数据。
            return _MODEL_ID_CACHE[cache_key]
        model_url = cls._url(base, "models")
        root = base.rsplit("/", 1)[0] if base.endswith(("/v1", "/v2")) else base
        for url in dict.fromkeys((model_url, f"{root}/models", f"{root}/info")):  # 依次尝试 /v1/models、/models、/info 三种常见探测地址。
            try:
                resp = await client.get(
                    url,
                    headers=request_headers(profile, profile.role, settings) if profile else {},
                    timeout=httpx.Timeout(connect=0.45, read=2.0, write=2.0, pool=1.0),
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        if "data" in data and isinstance(data["data"], list) and data["data"]:
                            mid = data["data"][0].get("id")
                            if mid:
                                _MODEL_ID_CACHE[cache_key] = str(mid)
                                return str(mid)
                        if "models" in data and isinstance(data["models"], list) and data["models"]:
                            m0 = data["models"][0]
                            if isinstance(m0, dict):
                                mid = m0.get("model") or m0.get("name") or m0.get("id")
                                if mid:
                                    _MODEL_ID_CACHE[cache_key] = str(mid)
                                    return str(mid)
                        if "model_id" in data:
                            _MODEL_ID_CACHE[cache_key] = str(data["model_id"])
                            return str(data["model_id"])
            except (httpx.ConnectError, httpx.ConnectTimeout):  # 连接失败说明服务不可达，继续尝试其他路径没有意义。
                break
            except Exception:
                continue
        raise ModelConfigurationError("No model ID could be discovered")

    @classmethod
    async def test_profile_connection(
        cls, db: AsyncSession, role: str, profile=None
    ) -> dict[str, Any]:
        """测试指定模型配置的连通性并回写状态，返回可直接展示给前端的字典。"""
        profiles = await cls.get_profiles(db)
        profile = profile or profiles.get(role)
        if profile and (profile.endpoint_url or "").strip():
            base_ep = profile.endpoint_url.strip().rstrip("/")
            _OFFLINE_COOLDOWN.pop((role, base_ep), None)  # 手动测试连通性时清除离线冷却，允许立即重试。
            _MODEL_ID_CACHE.pop((base_ep, profile.model_name or "auto"), None)
            for k in [key for key in list(_RERANK_COMPLETIONS_ENDPOINTS) if key[0] == base_ep]:
                _RERANK_COMPLETIONS_ENDPOINTS.discard(k)
        if not profile:
            return {"ok": False, "role": role, "status": "NOT_FOUND", "message": "未找到对应模型配置"}
        if role == "memory":
            return {"ok": True, "role": role, "status": "READY", "message": "本地上下文管理器可用"}

        endpoint = (profile.endpoint_url or "").strip()
        if not endpoint:  # 未配置端点时标记待命兜底并返回，不发起网络请求。
            profile.status = "STANDBY_FALLBACK"
            await db.commit()
            return {
                "ok": True,
                "role": role,
                "status": "STANDBY_FALLBACK",
                "latency_ms": 1,
                "message": f"{role} 端点尚未填写外部URL，当前处于内置高可用兜底模式",
            }

        t0 = time.perf_counter()
        probe_timeout = timeout_seconds(profile)
        is_qwen_probe = role == "reranker" and cls._is_qwen_reranker(profile, profile.model_name or "")
        if is_qwen_probe:
            probe_timeout = max(probe_timeout, float(settings.RERANKER_TIMEOUT_SEC))
        timeout_cfg = httpx.Timeout(connect=10.0, read=probe_timeout, write=10.0, pool=5.0)
        rerank_mode = None
        try:
            async with cls._client(timeout_cfg) as client:
                discovered_id = await cls._discover_model_id(client, endpoint, profile.model_name, profile)
                if role == "reranker":
                    # 与实际检索链路保持一致：llama.cpp 部署的 Qwen3-Reranker
                    # 通常不支持 /v1/rerank（501），此时自动走 /v1/completions 的 yes/no logprobs 打分。
                    is_qwen = cls._is_qwen_reranker(profile, discovered_id)
                    read_timeout = max(probe_timeout, float(settings.RERANKER_TIMEOUT_SEC)) if is_qwen else probe_timeout
                    scores, rerank_mode = await cls._probe_and_rerank_locked(
                        client, endpoint, discovered_id, profile,
                        (endpoint, discovered_id), "就业", ["就业帮扶", "医疗帮扶"],
                        read_timeout, is_qwen,
                    )
                    result = {"results": [{"index": i, "score": s} for i, s in enumerate(scores)]}
                    result_key = "results"
                else:
                    operation, payload, result_key = {
                        "chat": ("chat/completions", {
                            "messages": [{"role": "user", "content": "回复 OK"}], "max_tokens": 16
                        }, "choices"),
                        "embedding": ("embeddings", {"input": ["帮扶政策"]}, "data"),
                    }[role]
                    payload["model"] = discovered_id
                    url = cls._url(endpoint, operation)
                    if role == "chat":
                        url, payload = chat_probe_request(profile, discovered_id)
                        if "maas-api.cn-huabei-1.xf-yun.com/" in url and discovered_id.startswith("spark-"):
                            payload["thinking"] = {"type": "disabled"}
                    result = await cls._infer(client, url, role, payload, profile,
                                              timeout_sec=timeout_seconds(profile))
                ok_probe = bool(probe_response_text(result, chat_protocol(profile))) if role == "chat" else bool(result.get(result_key))
                if ok_probe and role == "embedding":
                    dimensions = len(result["data"][0]["embedding"])
                    configured = (profile.capability_json or {}).get("dimensions")
                    if configured and configured != dimensions:  # 维度不一致会导致向量检索错乱，直接报错并置为离线。
                        profile.status = "OFFLINE_FALLBACK"
                        await db.commit()
                        return {
                            "ok": False, "role": role, "status": profile.status,
                            "message": f"模型输出 {dimensions} 维，配置为 {configured} 维，请修正后重试。",
                        }

                latency_ms = int((time.perf_counter() - t0) * 1000)
                if ok_probe:
                    if discovered_id and discovered_id != "default":
                        profile.model_name = discovered_id
                    record_success(profile)
                    await db.commit()
                    return {
                        "ok": True,
                        "role": role,
                        "model_name": profile.model_name,
                        "endpoint_url": profile.endpoint_url,
                        "status": "READY",
                        "latency_ms": latency_ms,
                        "message": (
                            f"模型服务 [{profile.model_name}] ({endpoint}) 连通正常 "
                            f"({latency_ms} ms{f', {rerank_mode}' if rerank_mode else ''})"
                        ),
                    }
        except Exception as exc:  # 探测失败统一记录错误状态并返回结果，不向上抛异常。
            latency_ms = int((time.perf_counter() - t0) * 1000)
            record_error(profile, exc)
            await db.commit()
            return {
                "ok": False,
                "role": role,
                "status": "OFFLINE_FALLBACK",
                "latency_ms": latency_ms,
                "message": (profile.capability_json or {})["last_error"],
            }

        latency_ms = int((time.perf_counter() - t0) * 1000)
        profile.status = "OFFLINE_FALLBACK"
        await db.commit()
        return {
            "ok": False,
            "role": role,
            "status": "OFFLINE_FALLBACK",
            "latency_ms": latency_ms,
            "message": f"模型端点 {endpoint} 暂未响应，已自动切换至高可用兜底策略",
        }

    @classmethod
    async def chat_complete(
        cls,
        db: AsyncSession,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 512,
    ) -> Optional[str]:
        """调用 http://192.168.10.131:8081 对话模型"""
        return await cls.chat_messages(
            db,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=max_tokens,
            temperature=0.1,
            timeout_sec=6.0,
        )

    @classmethod
    async def chat_messages(
        cls,
        db: AsyncSession,
        *,
        messages: list[dict[str, str]],
        max_tokens: int = 2048,
        temperature: float = 0.25,
        timeout_sec: float = 60.0,
    ) -> Optional[str]:
        """支持多轮上下文的对话模型调用（带可用性探测与降级状态同步）。"""
        profiles = await cls.get_profiles(db)
        chat_profile = profiles.get("chat")
        if not chat_profile or not (chat_profile.endpoint_url or "").strip():  # 未配置对话模型时返回 None，由上层走确定性兜底。
            return None

        timeout_sec = timeout_seconds(chat_profile, timeout_sec)
        timeout_cfg = httpx.Timeout(connect=10.0, read=timeout_sec, write=10.0, pool=5.0)
        try:
            async with cls._client(timeout_cfg) as client:
                model_id = await cls._discover_model_id(
                    client, chat_profile.endpoint_url, chat_profile.model_name, chat_profile,
                )
                url, payload = chat_request(chat_profile, model_id, messages, max_tokens, temperature)
                data = await cls._infer(client, url, "chat", payload, chat_profile, timeout_sec=timeout_sec)
                text = response_text(data, chat_protocol(chat_profile))
                record_success(chat_profile)
                return text
        except Exception as exc:  # 对话调用失败只记录状态并返回 None，不打断主流程。
            record_error(chat_profile, exc)
            logger.warning("model.fallback role=chat error_type=%s", type(exc).__name__)
        return None

    @classmethod
    async def chat_messages_stream(cls, db, *, messages: list[dict[str, str]],
                                   max_tokens: int = 2048, temperature: float = 0.25,
                                   timeout_sec: float = 60.0):
        """流式对话：逐段 yield 模型生成的文本增量；不可用时 yield None 一次。

        与 chat_messages 使用相同的 chat profile / 模型发现逻辑，但请求
        stream=true 并按 OpenAI SSE 协议解析 choices[0].delta.content。
        """
        import json as _json

        profiles = await cls.get_profiles(db)
        chat_profile = profiles.get("chat")
        if not chat_profile or not (chat_profile.endpoint_url or "").strip():  # 流式接口未配置对话模型时直接 yield None 结束。
            yield None
            return

        base = chat_profile.endpoint_url.strip().rstrip("/")
        timeout_sec = timeout_seconds(chat_profile, timeout_sec)
        timeout_cfg = httpx.Timeout(connect=10.0, read=timeout_sec, write=10.0, pool=5.0)
        produced = False
        try:
            async with cls._client(timeout_cfg) as client:
                model_id = await cls._discover_model_id(client, base, chat_profile.model_name, chat_profile)
                url, payload = chat_request(chat_profile, model_id, messages, max_tokens, temperature, stream=True)
                headers = request_headers(chat_profile, "chat", settings)

                # 必须用 client.stream()：client.post() 会先 aread() 整个响应体，
                # 导致 SSE 在模型关闭连接后才一次性返回，失去真流式意义。
                async with client.stream(
                    "POST",
                    url,
                    json=payload,
                    headers=headers,
                    timeout=timeout_cfg,
                ) as response:
                    if not response.is_success:
                        await response.aread()
                        response.raise_for_status()

                    produced = False  # 重置产出标记，避免沿用外层的旧状态。
                    async for line in response.aiter_lines():
                        line = line.strip()
                        if not line.startswith("data:"):  # 跳过 SSE 注释、心跳等非 data 行。
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == "[DONE]":  # 收到 [DONE] 结束标记直接跳过。
                            continue
                        try:
                            data = _json.loads(payload)
                        except (ValueError, TypeError):  # 单条事件解析失败不影响整个流，继续读取后续分片。
                            continue
                        text = stream_text(data, chat_protocol(chat_profile))
                        if isinstance(text, str) and text:
                            produced = True
                            yield text
                if not produced:
                    raise ValueError("Empty model stream")  # 整条流没有任何正文时按失败处理，触发上层兜底。
                record_success(chat_profile)
        except Exception as exc:
            logger.warning("model.fallback role=chat_stream error_type=%s", type(exc).__name__)
            record_error(chat_profile, exc)
            if not produced:
                yield None

    @classmethod
    async def embed_query(
        cls, db: AsyncSession, text: str
    ) -> tuple[list[float], str]:
        """调用 http://192.168.10.131:8083 生成查询向量；掉线时回退本地特征向量"""
        profiles = await cls.get_profiles(db)
        emb_profile = profiles.get("embedding")
        if (
            emb_profile
            and (emb_profile.endpoint_url or "").strip()
            and emb_profile.status != "OFFLINE_FALLBACK"  # 已知离线时直接走本地特征向量，避免每次请求都重试远端。
        ):
            base = emb_profile.endpoint_url.strip().rstrip("/")
            timeout_cfg = httpx.Timeout(connect=0.8, read=2.5, write=2.0, pool=1.0)
            try:
                async with cls._client(timeout_cfg) as client:
                    model_id = emb_profile.model_name
                    if not model_id or model_id == "auto":
                        model_id = await cls._discover_model_id(client, base, model_id)
                        if model_id and model_id != "default":
                            emb_profile.model_name = model_id

                    url = (
                        base
                        if base.endswith("/embeddings")  # 端点可能已带 /v1 或 /embeddings，需按情况拼接避免重复。
                        else (f"{base}/embeddings" if base.endswith("/v1") else f"{base}/v1/embeddings")
                    )
                    r = await client.post(url, json={"model": model_id, "input": [text]}, timeout=timeout_cfg)
                    if r.status_code == 200:
                        data = r.json()
                        if isinstance(data, dict) and "data" in data and data["data"]:
                            vec = data["data"][0]["embedding"]
                            emb_profile.status = "READY"
                            return vec, f"ONLINE_EMBEDDING:{model_id}"
            except Exception:  # 嵌入调用失败降级为本地特征向量，保证检索不中断。
                emb_profile.status = "OFFLINE_FALLBACK"

        return compute_local_feature_vector(text), "LOCAL_FEATURE_VECTOR_V1"

    @classmethod
    async def embed_candidates(
        cls,
        db: Optional[AsyncSession],
        texts: list[str],
        profile=None,
        *,
        timeout_sec: Optional[float] = None,
    ) -> Optional[list[list[float]]]:
        """批量生成文本向量，并校验返回条数、顺序与维度；失败时返回 None。"""
        if profile is None:
            profile = (await cls.get_profiles(db)).get("embedding")
        if not profile or not (profile.endpoint_url or "").strip():
            return None
        eff_timeout = float(
            timeout_sec
            if timeout_sec is not None
            else (profile.capability_json or {}).get("timeout_sec", settings.EMBEDDING_TIMEOUT_SEC)
        )
        if len(texts) >= 20:  # 大批量适当放宽超时，避免服务端排队导致整批超时。
            eff_timeout = max(eff_timeout, 15.0)
        timeout_cfg = httpx.Timeout(connect=1.5, read=eff_timeout, write=2.0, pool=1.0)
        try:
            async with cls._client(timeout_cfg) as client:
                model = profile.model_name
                if not model or model == "auto":
                    model = await cls._discover_model_id(client, profile.endpoint_url, model, profile)
                data = await cls._infer(
                    client, cls._url(profile.endpoint_url, "embeddings"),
                    "embedding", {"model": model, "input": texts}, profile, timeout_sec=eff_timeout,
                )
                rows = sorted(data["data"], key=lambda row: row["index"])
                if [row["index"] for row in rows] != list(range(len(texts))):  # 服务端返回顺序不保证，先按 index 排序再校验完整性。
                    raise ValueError("invalid embedding indexes")
                vectors = [row["embedding"] for row in rows]
                if not vectors[0] or any(len(vector) != len(vectors[0]) for vector in vectors):  # 同批向量维度必须一致，否则无法比较。
                    raise ValueError("inconsistent embedding dimensions")
                dimensions = (profile.capability_json or {}).get("dimensions")
                if dimensions and len(vectors[0]) != dimensions:  # 与配置维度不符视为失败，避免污染既有向量索引。
                    raise ValueError("embedding dimensions differ from configured dimensions")
                profile.model_name = model
                profile.status = "READY"
                return vectors
        except Exception as exc:  # 嵌入失败标记离线并返回 None，由调用方回退。
            profile.status = "OFFLINE_FALLBACK"
            logger.warning("model.fallback role=embedding error_type=%s", type(exc).__name__)
            return None

    @staticmethod
    def _is_qwen_reranker(rr_profile: Any, model_id: str) -> bool:
        """判断该重排配置是否为 Qwen 系 reranker（需改走 completions 打分）。"""
        cap = getattr(rr_profile, "capability_json", None) or {}
        label = f"{model_id} {getattr(rr_profile, 'model_name', '')} {cap.get('nickname', '')}".lower()
        return "qwen" in label and "rerank" in label

    @staticmethod
    def _extract_qwen_yes_prob(choice: dict[str, Any]) -> float:
        """从 yes/no 的 logprobs 计算“匹配”概率；没有 logprobs 时退化为按文本首词判断。"""
        lp_info = (choice.get("logprobs") or {}).get("content") or []
        tops = (lp_info[0].get("top_logprobs") or []) if lp_info and isinstance(lp_info[0], dict) else []
        lp_map: dict[str, float] = {}
        for tok_entry in tops:
            if not isinstance(tok_entry, dict):
                continue
            tok = str(tok_entry.get("token") or "").strip().lower()
            if tok in ("yes", "no") and tok not in lp_map:
                lp_map[tok] = float(tok_entry.get("logprob", -12.0))  # 缺少 logprob 时给一个极低默认值，保证 softmax 仍可计算。
        if not lp_map:
            text_tok = str(choice.get("text") or "").strip().lower()
            if text_tok.startswith("yes"):  # 没有 logprobs 时退化为按文本首词判断，尽量给出可用分数。
                return 0.85
            if text_tok.startswith("no"):
                return 0.15
            return 0.5
        yes_lp = lp_map.get("yes", -12.0)
        no_lp = lp_map.get("no", -12.0)
        m = max(yes_lp, no_lp)
        exp_y = math.exp(yes_lp - m)  # 用 max 平移后再取指数，避免数值溢出。
        exp_n = math.exp(no_lp - m)
        return exp_y / max(exp_y + exp_n, 1e-12)

    @classmethod
    async def _rerank_qwen_completions(
        cls,
        client: httpx.AsyncClient,
        base: str,
        model_id: str,
        rr_profile: Any,
        query: str,
        documents: list[str],
        timeout_sec: float,
    ) -> list[float]:
        """Score documents using Qwen3-Reranker official yes/no logprobs via /v1/completions.

        中文说明：用 /v1/completions 的 yes/no logprobs 给文档打分，绕开 llama.cpp 不支持 /rerank 的问题。
        """
        comp_url = cls._url(base, "completions")
        q_clean = query[:95]
        prompts = [
            (
                "<|im_start|>system\n"
                'Judge yes or no.<|im_end|>\n'
                "<|im_start|>user\n"
                "<Instruct>: Does policy match and help this household?\n"
                f"<Query>: {q_clean}\n"
                f"<Document>: {doc[:85]}<|im_end|>\n"
                "<|im_start|>assistant\n<think>\n\n</think>\n\n"
            )
            for doc in documents
        ]
        all_scores: list[float] = []
        chunk_size = 8
        for offset in range(0, len(prompts), chunk_size):
            batch_prompts = prompts[offset:offset + chunk_size]
            try:
                payload = await cls._infer(
                    client,
                    comp_url,
                    "reranker",
                    {
                        "model": model_id,
                        "prompt": batch_prompts,
                        "max_tokens": 1,
                        "temperature": 0.0,
                        "logprobs": 4,
                        "cache_prompt": True,
                    },
                    rr_profile,
                    timeout_sec=timeout_sec,
                )
                choices = payload.get("choices") or []
                if len(choices) != len(batch_prompts):
                    raise ValueError("choices length mismatch")
                by_idx = {int(c.get("index", idx)): cls._extract_qwen_yes_prob(c) for idx, c in enumerate(choices)}
                all_scores.extend(by_idx[i] for i in range(len(batch_prompts)))
            except (httpx.ConnectError, httpx.ConnectTimeout):  # 连接类错误直接抛出，服务不可达时逐条重试没有意义。
                raise
            except Exception:
                # Fallback to bounded concurrent single-prompt calls if endpoint rejects array prompts
                sem = asyncio.Semaphore(4)  # 单条打分并发上限固定为 4，避免服务端被大量小请求打爆。

                async def _score_one(pr: str) -> float:
                    """给单条 prompt 打分：走一次 completions 调用并解析 yes 概率。"""
                    async with sem:
                        resp = await cls._infer(
                            client,
                            comp_url,
                            "reranker",
                            {"model": model_id, "prompt": pr, "max_tokens": 1, "temperature": 0.0, "logprobs": 8},
                            rr_profile,
                            timeout_sec=timeout_sec,
                        )
                        c0 = (resp.get("choices") or [{}])[0]
                        return cls._extract_qwen_yes_prob(c0)

                all_scores.extend(await asyncio.gather(*(_score_one(p) for p in batch_prompts)))
        return all_scores

    @classmethod
    async def _probe_and_rerank_locked(
        cls,
        client: httpx.AsyncClient,
        base: str,
        model_id: str,
        rr_profile: Any,
        rerank_cache_key: tuple[str, str],
        query: str,
        documents: list[str],
        read_timeout: float,
        is_qwen: bool,
    ) -> tuple[list[float], str]:
        """调用标准 /rerank 端点打分；Qwen 退化或失败时切换为 completions 方案。"""
        scores: list[float] = []
        rerank_err: Optional[Exception] = None
        try:
            batch_size = int((rr_profile.capability_json or {}).get("max_batch", settings.RERANKER_MAX_BATCH))
            for offset in range(0, len(documents), batch_size):
                batch = documents[offset:offset + batch_size]
                payload = await cls._infer(client, cls._url(base, "rerank"), "reranker", {
                    "model": model_id,
                    "query": query[:240],
                    "documents": [document[:200] for document in batch],
                }, rr_profile, timeout_sec=read_timeout)
                results = payload.get("results") or payload.get("data") or []
                indexed_scores = {
                    int(item["index"]): float(item.get("relevance_score", item.get("score")))
                    for item in results
                }
                if set(indexed_scores) != set(range(len(batch))):
                    raise ValueError("incomplete reranker response")
                scores.extend(indexed_scores[i] for i in range(len(batch)))
        except (httpx.ConnectError, httpx.ConnectTimeout):  # 同上：连接失败不进入业务降级分支。
            raise
        except Exception as exc:
            rerank_err = exc
            scores = []

        degenerate_qwen_scores = bool(  # Qwen reranker 在 /rerank 上可能返回全 0 的退化分数，需识别并切换打分方式。
            is_qwen
            and scores
            and min(scores) >= 0.0
            and max(abs(s) for s in scores) < 1e-4
        )
        if is_qwen and (rerank_err is not None or degenerate_qwen_scores):
            logger.info(
                "model.rerank_switch_to_qwen_completions model=%s reason=%s",
                model_id,
                "degenerate_rerank_scores" if degenerate_qwen_scores else type(rerank_err).__name__,
            )
            scores = await cls._rerank_qwen_completions(
                client, base, model_id, rr_profile, query, documents, read_timeout
            )
            if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT:
                _RERANK_COMPLETIONS_ENDPOINTS.add(rerank_cache_key)
        elif rerank_err is not None:
            raise rerank_err
        return scores, f"ONLINE_RERANKER:{model_id}"

    @classmethod
    async def rerank_candidates(
        cls,
        db: Optional[AsyncSession],
        query: str,
        documents: list[str],
    ) -> tuple[Optional[list[float]], str]:
        """
        调用 Reranker 模型对候选政策重排序。
        - 标准重排端点（BGE / vLLM / Cohere / Jina）走 /v1/rerank；
        - 若为 llama.cpp 部署的 Qwen3-Reranker（/v1/rerank 无分类头返回 <1e-4 的极小噪点值或 501），
          自动切换至 /v1/completions 的官方 yes/no logprobs 评分以获得真实排序区分度；
        - 当 Reranker 掉线、超时或未配置时，自动返回 (None, 'HYBRID_RRF_FALLBACK')。
        """
        if not documents:
            return [], "HYBRID_RRF_FALLBACK"

        profiles = await cls.get_profiles(db)
        rr_profile = profiles.get("reranker")
        if (
            not rr_profile
            or not (rr_profile.endpoint_url or "").strip()
        ):
            return None, "HYBRID_RRF_FALLBACK"

        cfg_timeout = float((rr_profile.capability_json or {}).get("timeout_sec", settings.RERANKER_TIMEOUT_SEC))
        base = rr_profile.endpoint_url.strip().rstrip("/")
        if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and _OFFLINE_COOLDOWN.get(("reranker", base), 0.0) > time.monotonic():  # 冷却期内直接返回兜底，避免反复连接失败拖慢请求。
            rr_profile.status = "OFFLINE_FALLBACK"
            return None, "HYBRID_RRF_FALLBACK"

        is_qwen_hint = cls._is_qwen_reranker(rr_profile, rr_profile.model_name or "")
        read_timeout = max(cfg_timeout, float(settings.RERANKER_TIMEOUT_SEC)) if is_qwen_hint else cfg_timeout
        timeout_cfg = httpx.Timeout(connect=0.45, read=read_timeout, write=2.0, pool=1.0)

        try:
            async with cls._client(timeout_cfg) as client:
                model_id = rr_profile.model_name
                if not model_id or model_id == "auto":
                    model_id = await cls._discover_model_id(client, base, model_id, rr_profile)
                    if model_id and model_id != "default":
                        rr_profile.model_name = model_id

                is_qwen = cls._is_qwen_reranker(rr_profile, model_id)
                if is_qwen:
                    read_timeout = max(read_timeout, float(settings.RERANKER_TIMEOUT_SEC))

                rerank_cache_key = (base, model_id)
                if is_qwen and rerank_cache_key not in _RERANK_COMPLETIONS_ENDPOINTS:  # 首次探测 Qwen 能力时加锁，避免并发请求重复探测。
                    loop = asyncio.get_running_loop()
                    probe_lock = _RERANK_PROBE_LOCKS.setdefault(loop, {}).setdefault(rerank_cache_key, asyncio.Lock())
                    async with probe_lock:
                        if rerank_cache_key in _RERANK_COMPLETIONS_ENDPOINTS:  # 拿到锁后可能已被其他协程完成探测，直接复用结果。
                            try:
                                scores = await cls._rerank_qwen_completions(
                                    client, base, model_id, rr_profile, query, documents, read_timeout
                                )
                                rr_profile.status = "READY"
                                return scores, f"ONLINE_RERANKER:{model_id}"
                            except Exception:
                                _RERANK_COMPLETIONS_ENDPOINTS.discard(rerank_cache_key)
                                _MODEL_ID_CACHE.pop((base, rr_profile.model_name or "auto"), None)
                                raise
                        scores_probe, mode_probe = await cls._probe_and_rerank_locked(
                            client, base, model_id, rr_profile, rerank_cache_key, query, documents, read_timeout, is_qwen
                        )
                        _OFFLINE_COOLDOWN.pop(("reranker", base), None)
                        rr_profile.status = "READY"
                        return scores_probe, mode_probe

                if is_qwen and rerank_cache_key in _RERANK_COMPLETIONS_ENDPOINTS:
                    try:
                        scores = await cls._rerank_qwen_completions(
                            client, base, model_id, rr_profile, query, documents, read_timeout
                        )
                        rr_profile.status = "READY"
                        return scores, f"ONLINE_RERANKER:{model_id}"
                    except Exception:
                        _RERANK_COMPLETIONS_ENDPOINTS.discard(rerank_cache_key)
                        _MODEL_ID_CACHE.pop((base, rr_profile.model_name or "auto"), None)
                        raise

                scores, mode = await cls._probe_and_rerank_locked(
                    client, base, model_id, rr_profile, rerank_cache_key, query, documents, read_timeout, is_qwen
                )
                _OFFLINE_COOLDOWN.pop(("reranker", base), None)
                rr_profile.status = "READY"
                return scores, mode
        except Exception as exc:
            rr_profile.status = "OFFLINE_FALLBACK"
            if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and isinstance(  # 仅对连接类错误设置离线冷却，业务错误不冷却以便尽快重试。
                exc, (httpx.ConnectError, httpx.ConnectTimeout, ModelConfigurationError)
            ):
                _OFFLINE_COOLDOWN[("reranker", base)] = time.monotonic() + _OFFLINE_COOLDOWN_SEC
            logger.warning("model.fallback role=reranker error_type=%s", type(exc).__name__)

        return None, "HYBRID_RRF_FALLBACK"

    @classmethod
    async def rerank_batches(
        cls,
        db: Optional[AsyncSession],
        batch_inputs: list[tuple[str, list[str]]],
    ) -> tuple[list[Optional[list[float]]], str]:
        """
        跨户合并批量重排（消除 50 户场景下 49 次逐户 HTTP 往返开销）：
        - 若为 Qwen3-Reranker (/v1/completions)，将全批所有 (query, doc) 展平按 28 条/批并发提交，50 户 ~190 对仅需 6~7 次请求（约 4.7s）；
        - 若为标准 /v1/rerank 端点，则复用同一连接池逐项重排；
        - 离线或异常时安全回退为 HYBRID_RRF_FALLBACK。
        """
        if not batch_inputs:
            return [], "HYBRID_RRF_FALLBACK"

        profiles = await cls.get_profiles(db)
        rr_profile = profiles.get("reranker")
        if not rr_profile or not (rr_profile.endpoint_url or "").strip():
            return [None for _ in batch_inputs], "HYBRID_RRF_FALLBACK"

        base = rr_profile.endpoint_url.strip().rstrip("/")
        if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and _OFFLINE_COOLDOWN.get(("reranker", base), 0.0) > time.monotonic():  # 批量重排同样受离线冷却保护。
            rr_profile.status = "OFFLINE_FALLBACK"
            return [None for _ in batch_inputs], "HYBRID_RRF_FALLBACK"

        cfg_timeout = float((rr_profile.capability_json or {}).get("timeout_sec", settings.RERANKER_TIMEOUT_SEC))
        read_timeout = max(cfg_timeout, 15.0)
        timeout_cfg = httpx.Timeout(connect=0.45, read=read_timeout, write=5.0, pool=2.0)

        try:
            async with cls._client(timeout_cfg) as client:
                model_id = rr_profile.model_name
                if not model_id or model_id == "auto":
                    model_id = await cls._discover_model_id(client, base, model_id, rr_profile)
                    if model_id and model_id != "default":
                        rr_profile.model_name = model_id

                if not cls._is_qwen_reranker(rr_profile, model_id):  # 标准 /rerank 端点逐项复用单户重排实现即可。
                    out_std: list[Optional[list[float]]] = []
                    last_mode = "HYBRID_RRF_FALLBACK"
                    for q, docs in batch_inputs:
                        sc, md = await cls.rerank_candidates(db, q, docs)
                        out_std.append(sc)
                        if sc is not None:
                            last_mode = md
                    return out_std, last_mode

                comp_url = cls._url(base, "completions")
                flat_prompts: list[str] = []
                slices: list[tuple[int, int]] = []
                for q, docs in batch_inputs:
                    s_i = len(flat_prompts)
                    q_clean = q[:95]
                    for doc in docs:
                        flat_prompts.append(
                            "<|im_start|>system\n"
                            "Judge yes or no.<|im_end|>\n"
                            "<|im_start|>user\n"
                            "<Instruct>: Does policy match and help this household?\n"
                            f"<Query>: {q_clean}\n"
                            f"<Document>: {doc[:85]}<|im_end|>\n"
                            "<|im_start|>assistant\n<think>\n\n</think>\n\n"
                        )
                    slices.append((s_i, len(flat_prompts)))

                flat_scores: list[float] = []
                chunk_sz = 12  # 分块大小兼顾吞吐与单请求体积，避免请求体过大被拒。
                chunks = [
                    (offset, flat_prompts[offset:offset + chunk_sz])
                    for offset in range(0, len(flat_prompts), chunk_sz)
                ]

                async def _score_chunk(offset: int, sub_p: list[str]) -> tuple[int, list[float]]:
                    """对一组 prompt 分块打分，按 index 还原顺序并校验条数。"""
                    payload = await cls._infer(
                        client,
                        comp_url,
                        "reranker",
                        {
                            "model": model_id,
                            "prompt": sub_p,
                            "max_tokens": 1,
                            "temperature": 0.0,
                            "logprobs": 4,
                            "cache_prompt": True,
                        },
                        rr_profile,
                        timeout_sec=read_timeout,
                    )
                    choices = payload.get("choices") or []
                    if len(choices) != len(sub_p):
                        raise ValueError("batch reranker choices length mismatch")
                    by_idx = {int(c.get("index", idx)): cls._extract_qwen_yes_prob(c) for idx, c in enumerate(choices)}
                    return offset, [by_idx[i] for i in range(len(sub_p))]

                # 并发提交各分块：服务端有多槽位时才能吃满并发，避免把整批串行化后
                # 反而比逐户并发更慢。分块数受 RERANKER_CONCURRENCY 约束。
                chunk_sem = asyncio.Semaphore(max(1, int(settings.RERANKER_CONCURRENCY)))
                chunk_results: list[tuple[int, list[float]]] = []

                async def _guarded(offset: int, sub_p: list[str]) -> tuple[int, list[float]]:
                    """在分块并发上限内执行 _score_chunk，避免同时打满服务端。"""
                    async with chunk_sem:
                        return await _score_chunk(offset, sub_p)

                chunk_results = list(await asyncio.gather(*[
                    _guarded(offset, sub_p) for offset, sub_p in chunks
                ]))
                flat_scores = [0.0] * len(flat_prompts)  # 预分配结果数组并按 offset 回填，保持与输入顺序一致。
                for offset, sub_scores in chunk_results:
                    flat_scores[offset:offset + len(sub_scores)] = sub_scores

                _OFFLINE_COOLDOWN.pop(("reranker", base), None)
                rr_profile.status = "READY"
                if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT:
                    _RERANK_COMPLETIONS_ENDPOINTS.add((base, model_id))
                grouped = [flat_scores[s_i:e_i] for s_i, e_i in slices]
                return grouped, f"ONLINE_RERANKER:{model_id}"
        except Exception as exc:  # 批量失败统一返回 None 列表，由上层逐户回退。
            rr_profile.status = "OFFLINE_FALLBACK"
            if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, ModelConfigurationError)
            ):
                _OFFLINE_COOLDOWN[("reranker", base)] = time.monotonic() + _OFFLINE_COOLDOWN_SEC
            logger.warning("model.fallback role=reranker_batch error_type=%s", type(exc).__name__)
            return [None for _ in batch_inputs], "HYBRID_RRF_FALLBACK"


_ORIGINAL_RERANK_CANDIDATES_FUNC = ModelGateway.rerank_candidates.__func__
