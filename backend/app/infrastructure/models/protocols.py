"""Wire formats for OpenAI Chat Completions and Anthropic Messages."""

import re
from ipaddress import ip_address
from urllib.parse import urlsplit, urlunsplit

import httpx


class ModelConfigurationError(ValueError):
    """A model configuration needs a user-supplied value."""


class ProbeOutputLimitError(ValueError):
    """The provider reached its generation limit before producing probe text."""


def operation_url(endpoint: str, operation: str) -> str:
    parts = urlsplit(endpoint.strip())
    path = parts.path.rstrip("/")
    suffix = "/" + operation
    if path.endswith(suffix):
        return urlunsplit(parts._replace(path=path))
    if re.search(r"/v\d+$", path):
        path += suffix
    else:
        path += "/v1" + suffix
    return urlunsplit(parts._replace(path=path))


def chat_protocol(profile) -> str:
    configured = (profile.capability_json or {}).get("protocol", "auto")
    if configured in ("openai", "anthropic"):
        return configured
    path = urlsplit(profile.endpoint_url).path.rstrip("/")
    return "anthropic" if "/anthropic" in path or path.endswith("/messages") else "openai"


def request_headers(profile, role: str, settings) -> dict:
    key = (profile.capability_json or {}).get("_api_key") if profile else None
    if key is None and (profile is None or profile.profile_id.endswith("_DEFAULT")):
        key = getattr(settings, f"{role.upper()}_MODEL_API_KEY")
    headers = {}
    if role == "chat" and profile and chat_protocol(profile) == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        if key and key != "EMPTY":
            headers["x-api-key"] = key
    elif key and key != "EMPTY":
        headers["Authorization"] = f"Bearer {key}"
    return headers


def chat_request(profile, model, messages, max_tokens, temperature, *, stream=False):
    protocol = chat_protocol(profile)
    operation = "messages" if protocol == "anthropic" else "chat/completions"
    payload = {"model": model, "max_tokens": max_tokens, "temperature": temperature, "stream": stream}
    if protocol == "anthropic":
        payload["messages"] = [message for message in messages if message["role"] != "system"]
        system = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
        if system:
            payload["system"] = system
    else:
        payload["messages"] = messages
        # Optional local-model extensions must be explicitly configured.
        if (profile.capability_json or {}).get("disable_thinking"):
            payload["chat_template_kwargs"] = {"enable_thinking": False}
    host = urlsplit(profile.endpoint_url).hostname or ""
    if protocol == "openai" and is_local_model_host(host):
        payload["cache_prompt"] = True
    if host == "maas-api.cn-huabei-1.xf-yun.com" and model.startswith("spark-"):
        payload.pop("temperature", None)
        if protocol == "openai":
            payload["max_completion_tokens"] = payload.pop("max_tokens")
        if (profile.capability_json or {}).get("disable_thinking"):
            payload.pop("chat_template_kwargs", None)
            payload["thinking"] = {"type": "disabled"}
    return operation_url(profile.endpoint_url, operation), payload


def chat_probe_request(profile, model):
    url, payload = chat_request(
        profile, model, [{"role": "user", "content": "只回复 OK，无需解释。"}], 128, 0.1,
    )
    host = urlsplit(url).hostname or ""
    if (
        chat_protocol(profile) == "openai"
        and any(family in model.lower() for family in ("qwen3.5", "qwen3.6"))
        and is_local_model_host(host)
    ):
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    return url, payload


def is_local_model_host(host: str) -> bool:
    if host in {"localhost", "host.docker.internal"}:
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def response_text(data, protocol):
    if not isinstance(data, dict) or data.get("error"):
        raise ValueError("Provider returned an error or invalid JSON object")
    if protocol == "anthropic":
        text = "".join(block.get("text", "") for block in data.get("content", [])
                       if isinstance(block, dict) and block.get("type") == "text")
    else:
        choices = data.get("choices") or []
        text = choices[0].get("message", {}).get("content") if choices else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Provider returned no text")
    return text


def probe_response_text(data, protocol):
    try:
        return response_text(data, protocol)
    except ValueError:
        if isinstance(data, dict) and not data.get("error"):
            if protocol == "anthropic":
                limited = data.get("stop_reason") == "max_tokens"
            else:
                choices = data.get("choices")
                limited = (isinstance(choices, list) and choices
                           and isinstance(choices[0], dict)
                           and choices[0].get("finish_reason") == "length")
            if limited:
                raise ProbeOutputLimitError() from None
        raise


def stream_text(data, protocol):
    if data.get("error") or data.get("type") == "error":
        raise ValueError("Provider reported a stream error")
    if protocol == "anthropic":
        if data.get("type") == "content_block_delta":
            delta = data.get("delta") or {}
            return delta.get("text") if delta.get("type") == "text_delta" else None
        if data.get("type") == "content_block_start":
            block = data.get("content_block") or {}
            return block.get("text") if block.get("type") == "text" else None
        return None
    choices = data.get("choices") or []
    return (choices[0].get("delta") or {}).get("content") if choices else None


def timeout_seconds(profile, minimum=30.0):
    value = (profile.capability_json or {}).get("timeout_sec", 60)
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not 1 <= value <= 180:
        value = 60
    return float(value) if "timeout_sec" in (profile.capability_json or {}) else max(float(value), minimum)


def connection_error(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        explanations = {
            400: "请求参数或模型 ID 不被服务接受，请核对模型 ID 与接口协议",
            401: "API Key 无效或缺失，请核对该服务的密钥",
            403: "服务拒绝访问，请检查模型权限、套餐或访问限制",
            404: "接口路径或模型 ID 不存在，请核对服务地址和模型 ID",
            429: "请求受限，请检查调用额度、余额或并发限制",
        }
        return f"HTTP {code}，" + explanations.get(code, "模型服务返回错误，请检查服务状态")
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "连接或响应超时，请检查网络或增大响应超时"
    if isinstance(exc, httpx.ConnectError):
        return "无法建立连接，请检查域名解析、网络或证书配置"
    if isinstance(exc, ModelConfigurationError):
        return "未能识别模型，请填写服务商提供的准确模型 ID（例如 spark-x2.6）"
    if isinstance(exc, ProbeOutputLimitError):
        return "已连接模型服务，但检测请求用完输出额度仍未生成正文，请检查模型服务的思考和输出设置。"
    if isinstance(exc, ValueError):
        return "返回内容不符合所选协议，或模型未输出正文，请核对协议和输出设置"
    return f"调用失败（{type(exc).__name__}），请检查服务配置"


def record_error(profile, exc):
    cap = dict(profile.capability_json or {})
    cap["last_error"] = connection_error(exc)
    profile.capability_json = cap
    profile.status = "OFFLINE_FALLBACK"


def record_success(profile):
    cap = dict(profile.capability_json or {})
    cap.pop("last_error", None)
    profile.capability_json = cap
    profile.status = "READY"
