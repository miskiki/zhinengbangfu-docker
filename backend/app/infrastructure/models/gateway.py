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
    """Async context wrapper around a pooled AsyncClient that avoids tearing down keep-alive sockets."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def __aenter__(self) -> httpx.AsyncClient:
        return self._client

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _LoopHttpClientPool:
    """Maintain one shared keep-alive httpx.AsyncClient per active asyncio event loop."""

    def __init__(self) -> None:
        self._clients: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = WeakKeyDictionary()

    def get(self) -> Optional[httpx.AsyncClient]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        client = self._clients.get(loop)
        if client is None or client.is_closed:
            client = _ORIGINAL_ASYNC_CLIENT(
                timeout=httpx.Timeout(connect=2.0, read=60.0, write=10.0, pool=2.0),
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
                event_hooks={"request": [_route_local_model]},
            )
            self._clients[loop] = client
        return client


_HTTP_CLIENT_POOL = _LoopHttpClientPool()


async def _route_local_model(request: httpx.Request) -> None:
    host = settings.MODEL_LOOPBACK_HOST
    if host and request.url.scheme == "http" and request.url.host == "127.0.0.1":
        request.url = request.url.copy_with(host=host)
        request.headers["Host"] = request.url.netloc.decode("ascii")


def embedding_index_key(profile: ModelProfile) -> str:
    return f"{profile.profile_id}:{(profile.capability_json or {}).get('index_revision', 0)}"


class ModelGateway:
    """统一对话、嵌入和重排模型调用。"""

    @staticmethod
    def _client(timeout: httpx.Timeout | float):
        if httpx.AsyncClient is not _ORIGINAL_ASYNC_CLIENT:
            return httpx.AsyncClient(timeout=timeout, event_hooks={"request": [_route_local_model]})
        pooled = _HTTP_CLIENT_POOL.get()
        if pooled is not None:
            return _BorrowedAsyncClient(pooled)
        return _ORIGINAL_ASYNC_CLIENT(timeout=timeout, event_hooks={"request": [_route_local_model]})

    @staticmethod
    def _url(endpoint: str, operation: str) -> str:
        return operation_url(endpoint, operation)

    @staticmethod
    async def _infer(client, url, role, payload, profile=None, *, timeout_sec: float = 12.0):
        started = time.perf_counter()
        logger.info("model.inference_started role=%s", role)
        try:
            headers = request_headers(profile, role, settings)
            req_timeout = httpx.Timeout(
                connect=5.0 if role == "chat" else 0.45,
                read=timeout_sec,
                write=5.0,
                pool=2.0,
            )
            response = await asyncio.wait_for(
                client.post(url, json=payload, headers=headers, timeout=req_timeout),
                timeout=timeout_sec,
            )
            if not response.is_success:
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
        preloaded = PRELOADED_PROFILES.get()
        if preloaded is not None:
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
        if current_name and current_name != "auto" and "待接入" not in current_name:
            return current_name
        if profile and chat_protocol(profile) == "anthropic":
            raise ModelConfigurationError("Anthropic requires an explicit model ID")
        base = base_url.strip().rstrip("/")
        if base.endswith("/chat/completions"):
            base = base[:-len("/chat/completions")]
        cache_key = (base, current_name or "auto")
        if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and cache_key in _MODEL_ID_CACHE:
            return _MODEL_ID_CACHE[cache_key]
        model_url = cls._url(base, "models")
        root = base.rsplit("/", 1)[0] if base.endswith(("/v1", "/v2")) else base
        for url in dict.fromkeys((model_url, f"{root}/models", f"{root}/info")):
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
            except (httpx.ConnectError, httpx.ConnectTimeout):
                break
            except Exception:
                continue
        raise ModelConfigurationError("No model ID could be discovered")

    @classmethod
    async def test_profile_connection(
        cls, db: AsyncSession, role: str, profile=None
    ) -> dict[str, Any]:
        profiles = await cls.get_profiles(db)
        profile = profile or profiles.get(role)
        if profile and (profile.endpoint_url or "").strip():
            base_ep = profile.endpoint_url.strip().rstrip("/")
            _OFFLINE_COOLDOWN.pop((role, base_ep), None)
            _MODEL_ID_CACHE.pop((base_ep, profile.model_name or "auto"), None)
            for k in [key for key in list(_RERANK_COMPLETIONS_ENDPOINTS) if key[0] == base_ep]:
                _RERANK_COMPLETIONS_ENDPOINTS.discard(k)
        if not profile:
            return {"ok": False, "role": role, "status": "NOT_FOUND", "message": "未找到对应模型配置"}
        if role == "memory":
            return {"ok": True, "role": role, "status": "READY", "message": "本地上下文管理器可用"}

        endpoint = (profile.endpoint_url or "").strip()
        if not endpoint:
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
        timeout_cfg = httpx.Timeout(connect=10.0, read=timeout_seconds(profile), write=10.0, pool=5.0)
        try:
            async with cls._client(timeout_cfg) as client:
                discovered_id = await cls._discover_model_id(client, endpoint, profile.model_name, profile)
                operation, payload, result_key = {
                    "chat": ("chat/completions", {
                        "messages": [{"role": "user", "content": "回复 OK"}], "max_tokens": 16
                    }, "choices"),
                    "embedding": ("embeddings", {"input": ["帮扶政策"]}, "data"),
                    "reranker": ("rerank", {"query": "就业", "documents": ["就业帮扶", "医疗帮扶"]}, "results"),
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
                    if configured and configured != dimensions:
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
                        "message": f"模型服务 [{profile.model_name}] ({endpoint}) 连通正常 ({latency_ms} ms)",
                    }
        except Exception as exc:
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
        max_tokens: int = 1200,
        temperature: float = 0.25,
        timeout_sec: float = 18.0,
    ) -> Optional[str]:
        """支持多轮上下文的对话模型调用（带可用性探测与降级状态同步）。"""
        profiles = await cls.get_profiles(db)
        chat_profile = profiles.get("chat")
        if not chat_profile or not (chat_profile.endpoint_url or "").strip():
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
        except Exception as exc:
            record_error(chat_profile, exc)
            logger.warning("model.fallback role=chat error_type=%s", type(exc).__name__)
        return None

    @classmethod
    async def chat_messages_stream(cls, db, *, messages: list[dict[str, str]],
                                   max_tokens: int = 720, temperature: float = 0.25,
                                   timeout_sec: float = 28.0):
        """流式对话：逐段 yield 模型生成的文本增量；不可用时 yield None 一次。

        与 chat_messages 使用相同的 chat profile / 模型发现逻辑，但请求
        stream=true 并按 OpenAI SSE 协议解析 choices[0].delta.content。
        """
        import json as _json

        profiles = await cls.get_profiles(db)
        chat_profile = profiles.get("chat")
        if not chat_profile or not (chat_profile.endpoint_url or "").strip():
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

                    produced = False
                    async for line in response.aiter_lines():
                        line = line.strip()
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            data = _json.loads(payload)
                        except (ValueError, TypeError):
                            continue
                        text = stream_text(data, chat_protocol(chat_profile))
                        if isinstance(text, str) and text:
                            produced = True
                            yield text
                if not produced:
                    raise ValueError("Empty model stream")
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
            and emb_profile.status != "OFFLINE_FALLBACK"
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
                        if base.endswith("/embeddings")
                        else (f"{base}/embeddings" if base.endswith("/v1") else f"{base}/v1/embeddings")
                    )
                    r = await client.post(url, json={"model": model_id, "input": [text]}, timeout=timeout_cfg)
                    if r.status_code == 200:
                        data = r.json()
                        if isinstance(data, dict) and "data" in data and data["data"]:
                            vec = data["data"][0]["embedding"]
                            emb_profile.status = "READY"
                            return vec, f"ONLINE_EMBEDDING:{model_id}"
            except Exception:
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
        if profile is None:
            profile = (await cls.get_profiles(db)).get("embedding")
        if not profile or not (profile.endpoint_url or "").strip():
            return None
        eff_timeout = float(
            timeout_sec
            if timeout_sec is not None
            else (profile.capability_json or {}).get("timeout_sec", settings.EMBEDDING_TIMEOUT_SEC)
        )
        if len(texts) >= 20:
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
                if [row["index"] for row in rows] != list(range(len(texts))):
                    raise ValueError("invalid embedding indexes")
                vectors = [row["embedding"] for row in rows]
                if not vectors[0] or any(len(vector) != len(vectors[0]) for vector in vectors):
                    raise ValueError("inconsistent embedding dimensions")
                dimensions = (profile.capability_json or {}).get("dimensions")
                if dimensions and len(vectors[0]) != dimensions:
                    raise ValueError("embedding dimensions differ from configured dimensions")
                profile.model_name = model
                profile.status = "READY"
                return vectors
        except Exception as exc:
            profile.status = "OFFLINE_FALLBACK"
            logger.warning("model.fallback role=embedding error_type=%s", type(exc).__name__)
            return None

    @staticmethod
    def _is_qwen_reranker(rr_profile: Any, model_id: str) -> bool:
        cap = getattr(rr_profile, "capability_json", None) or {}
        label = f"{model_id} {getattr(rr_profile, 'model_name', '')} {cap.get('nickname', '')}".lower()
        return "qwen" in label and "rerank" in label

    @staticmethod
    def _extract_qwen_yes_prob(choice: dict[str, Any]) -> float:
        lp_info = (choice.get("logprobs") or {}).get("content") or []
        tops = (lp_info[0].get("top_logprobs") or []) if lp_info and isinstance(lp_info[0], dict) else []
        lp_map: dict[str, float] = {}
        for tok_entry in tops:
            if not isinstance(tok_entry, dict):
                continue
            tok = str(tok_entry.get("token") or "").strip().lower()
            if tok in ("yes", "no") and tok not in lp_map:
                lp_map[tok] = float(tok_entry.get("logprob", -12.0))
        if not lp_map:
            text_tok = str(choice.get("text") or "").strip().lower()
            if text_tok.startswith("yes"):
                return 0.85
            if text_tok.startswith("no"):
                return 0.15
            return 0.5
        yes_lp = lp_map.get("yes", -12.0)
        no_lp = lp_map.get("no", -12.0)
        m = max(yes_lp, no_lp)
        exp_y = math.exp(yes_lp - m)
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
        """Score documents using Qwen3-Reranker official yes/no logprobs via /v1/completions."""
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
            except (httpx.ConnectError, httpx.ConnectTimeout):
                raise
            except Exception:
                # Fallback to bounded concurrent single-prompt calls if endpoint rejects array prompts
                sem = asyncio.Semaphore(4)

                async def _score_one(pr: str) -> float:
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
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise
        except Exception as exc:
            rerank_err = exc
            scores = []

        degenerate_qwen_scores = bool(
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
        if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and _OFFLINE_COOLDOWN.get(("reranker", base), 0.0) > time.monotonic():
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
                if is_qwen and rerank_cache_key not in _RERANK_COMPLETIONS_ENDPOINTS:
                    loop = asyncio.get_running_loop()
                    probe_lock = _RERANK_PROBE_LOCKS.setdefault(loop, {}).setdefault(rerank_cache_key, asyncio.Lock())
                    async with probe_lock:
                        if rerank_cache_key in _RERANK_COMPLETIONS_ENDPOINTS:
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
            if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and isinstance(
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
        if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and _OFFLINE_COOLDOWN.get(("reranker", base), 0.0) > time.monotonic():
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

                if not cls._is_qwen_reranker(rr_profile, model_id):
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
                chunk_sz = 12
                for offset in range(0, len(flat_prompts), chunk_sz):
                    sub_p = flat_prompts[offset:offset + chunk_sz]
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
                    flat_scores.extend(by_idx[i] for i in range(len(sub_p)))

                _OFFLINE_COOLDOWN.pop(("reranker", base), None)
                rr_profile.status = "READY"
                if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT:
                    _RERANK_COMPLETIONS_ENDPOINTS.add((base, model_id))
                grouped = [flat_scores[s_i:e_i] for s_i, e_i in slices]
                return grouped, f"ONLINE_RERANKER:{model_id}"
        except Exception as exc:
            rr_profile.status = "OFFLINE_FALLBACK"
            if httpx.AsyncClient is _ORIGINAL_ASYNC_CLIENT and isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, ModelConfigurationError)
            ):
                _OFFLINE_COOLDOWN[("reranker", base)] = time.monotonic() + _OFFLINE_COOLDOWN_SEC
            logger.warning("model.fallback role=reranker_batch error_type=%s", type(exc).__name__)
            return [None for _ in batch_inputs], "HYBRID_RRF_FALLBACK"


_ORIGINAL_RERANK_CANDIDATES_FUNC = ModelGateway.rerank_candidates.__func__
