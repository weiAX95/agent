"""Model-provider boundary for the production chat application."""

import json
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import openai
from langchain.chat_models import init_chat_model

from src.agent.model_routing import RouteUnavailable, breaker_for
from src.agent.physical_transport import AsyncMeteredClient, MeteredClient


MODEL_ERROR_MESSAGES = {
    "MODEL_TIMEOUT": "模型响应超时，请使用新的 request_id 重试。",
    "MODEL_RATE_LIMITED": "模型服务繁忙，请稍后使用新的 request_id 重试。",
    "MODEL_ROUTE_UNAVAILABLE": "本轮没有兼容且可用的模型，请稍后使用新的 request_id 重试。",
    "MODEL_UNAVAILABLE": "模型服务暂不可用，请稍后使用新的 request_id 重试。",
    "MODEL_AUTH_FAILED": "模型服务配置不可用，请联系管理员。",
    # Run 失败重放需与首次 SSE 使用相同的安全提示。
    "RUN_STEP_LIMIT_EXCEEDED": "执行步数已达上限",
    "RUN_DEADLINE_EXCEEDED": "本轮执行已超时",
}


@dataclass(frozen=True)
class ModelGatewayConfig:
    profile: str
    model: str
    base_url: str
    api_key: str = field(repr=False)
    timeout_seconds: float
    max_retries: int
    routed: bool = False
    fallback: "ModelGatewayConfig | None" = None

    @classmethod
    def from_env(cls, profile: str | None = None) -> "ModelGatewayConfig":
        profiles = _profile_definitions()
        selected = profile or default_profile_name(profiles)
        if selected not in profiles:
            raise ValueError("未知的模型档位")
        definition = profiles[selected]
        model = definition["model"].strip()
        base_url = definition["base_url"].strip()
        api_key = os.getenv(definition["api_key_env"], "").strip()
        if not model or not api_key:
            raise ValueError(f"模型档位 {selected} 缺少模型名或 {definition['api_key_env']}")
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError(f"模型档位 {selected} 的 base_url 必须是无凭证的 HTTP(S) 地址")
        try:
            timeout = float(os.getenv("MODEL_TIMEOUT_SECONDS", "60"))
            retries = int(os.getenv("MODEL_MAX_RETRIES", "0"))
        except ValueError as exc:
            raise ValueError("MODEL_TIMEOUT_SECONDS 或 MODEL_MAX_RETRIES 格式无效") from exc
        if not 5 <= timeout <= 300 or not 0 <= retries <= 2:
            raise ValueError("模型超时须为 5–300 秒，重试次数须为 0–2")
        target = definition.get("fallback_profile")
        routed = bool(target or any(item.get("fallback_profile") == selected for item in profiles.values()))
        if routed:
            if os.getenv("OPENAI_CUSTOM_HEADERS", "").strip():
                raise ValueError("受控路由禁止跨档位共享 OPENAI_CUSTOM_HEADERS")
            if retries:
                raise ValueError("受控路由要求 MODEL_MAX_RETRIES=0，防止隐式重复发送")
            if (parsed.scheme != "https" or parsed.port == 0 or len(model) > 128
                    or "@" in parsed.netloc or any(c.isspace() for c in base_url)):
                raise ValueError("路由档位需要无凭证 HTTPS 地址及不超过 128 字符的模型名")
        return cls(selected, model, base_url.rstrip("/"), api_key, timeout, retries,
                   routed, cls.from_env(target) if target else None)


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("模型档位配置存在重复键")
        result[key] = value
    return result


def _validate_routes(profiles):
    """路由必须显式、单跳且属于同一兼容组。不同模型名确保现有价格账本可区分。"""
    for name, source in profiles.items():
        if "compatibility_group" in source:
            group = source["compatibility_group"]
            if not isinstance(group, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", group):
                raise ValueError("模型兼容组无效")
        if "fallback_profile" not in source:
            continue
        target = source["fallback_profile"]
        if not isinstance(target, str) or target not in profiles or target == name:
            raise ValueError("备用档位不存在或指向自身")
        backup = profiles[target]
        if ("fallback_profile" in backup or not source.get("compatibility_group")
                or source["compatibility_group"] != backup.get("compatibility_group")
                or source["model"].strip() == backup["model"].strip()):
            raise ValueError("主备模型需同组、异名，且禁止多跳路由")


def _profile_definitions() -> dict[str, dict[str, str]]:
    legacy = {"model": os.getenv("OPENAI_MODEL", ""),
              "base_url": os.getenv("OPENAI_BASE_URL", ""),
              "api_key_env": "OPENAI_API_KEY"}
    raw = os.getenv("MODEL_UPSTREAMS_JSON", "").strip()
    if not raw:
        return {"default": legacy}
    try:
        profiles = json.loads(raw, object_pairs_hook=_unique_fields)
    except ValueError as exc:
        raise ValueError("MODEL_UPSTREAMS_JSON 必须是 JSON 对象") from exc
    if not isinstance(profiles, dict):
        raise ValueError("MODEL_UPSTREAMS_JSON 必须是 JSON 对象")
    if all(legacy[key].strip() for key in ("model", "base_url")) and "default" not in profiles:
        profiles = {"default": legacy, **profiles}
    if not 1 <= len(profiles) <= 10:
        raise ValueError("模型档位总数必须为 1–10 个")
    for name, entry in profiles.items():
        if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name)
                or not isinstance(entry, dict)
                or any(not isinstance(entry.get(key), str) or not entry[key].strip()
                       for key in ("model", "base_url", "api_key_env"))
                or not re.fullmatch(r"[A-Z][A-Z0-9_]*", entry["api_key_env"])):
            raise ValueError("模型档位名称或配置无效")
    _validate_routes(profiles)
    return profiles


def available_profiles() -> list[dict[str, str]]:
    """Public metadata only; API keys and their environment variable names stay private."""
    profiles = _profile_definitions()
    return [
        {"id": name, "model": entry["model"],
         **({"fallback_profile": entry["fallback_profile"]} if "fallback_profile" in entry else {})}
        for name, entry in profiles.items()
    ]


def default_profile_name(profiles: dict | None = None) -> str:
    definitions = profiles if profiles is not None else _profile_definitions()
    selected = os.getenv("MODEL_DEFAULT_PROFILE", "").strip() or next(iter(definitions))
    if selected not in definitions:
        raise ValueError("默认模型档位不存在")
    return selected


def route_health() -> list[dict]:
    """仅返回本 Worker 的健康状态，避免泄露密钥、上游 URL 和请求明细。"""
    profiles = _profile_definitions()
    enabled = {key for key, item in profiles.items() if item.get("fallback_profile")}
    enabled.update(item["fallback_profile"] for item in profiles.values() if item.get("fallback_profile"))
    return [{"profile": name, **breaker_for(name).snapshot()} for name in sorted(enabled)]


def build_model(config: ModelGatewayConfig, *, _as_backup: bool = False):
    """Retry only an individual upstream model call, never an entire agent run."""
    from api.usage_attempt_sink import DatabaseAttemptSink
    from src.agent.exact_cache import cache_settings, cached_chat_model

    policy = cache_settings()
    sink = DatabaseAttemptSink()
    # HTTP 传输每发送一次都会触发登记；SDK 内部重试也会得到新的 call_id。
    sync_client = MeteredClient(sink, "openai", config.model)
    async_client = AsyncMeteredClient(sink, "openai", config.model)
    params = dict(
        model=config.model,
        base_url=config.base_url,
        api_key=config.api_key,
        timeout=config.timeout_seconds,
        max_retries=config.max_retries,
        # 不接受进程全局的 LangChain 缓存，否则会绕开身份和权限隔离。
        cache=False,
        http_client=sync_client,
        http_async_client=async_client,
    )
    if not config.routed:
        if policy:
            return cached_chat_model(config.profile, params)
        return init_chat_model(model_provider="openai", **params)

    from langchain_openai import ChatOpenAI
    from src.agent.routed_model import RoutedChatOpenAI

    # SDK 会自动读取全局组织和项目。多上游不应把某一供应商的身份头转交另一家。
    factory = ChatOpenAI if _as_backup else RoutedChatOpenAI
    model = factory(**params, stream_usage=True, default_headers={"Accept-Encoding": "identity"})
    model.openai_organization = None
    for client in (model.root_client, model.root_async_client):
        client.organization = None
        client.project = None
    if _as_backup:
        return model
    # 每个候选独立建连和计量，备用端禁止再次路由。
    backup = build_model(config.fallback, _as_backup=True) if config.fallback else None
    return model.configure_route(
        config.profile, config.fallback.profile if config.fallback else None, backup,
    )


def classify_model_error(exc: Exception) -> tuple[str, str] | None:
    """Return a stable client code without exposing upstream error text."""
    seen: set[int] = set()
    current: BaseException | None = exc
    for _ in range(5):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        code = None
        if isinstance(current, RouteUnavailable):
            code = "MODEL_ROUTE_UNAVAILABLE"
        elif isinstance(current, openai.APITimeoutError):
            code = "MODEL_TIMEOUT"
        elif isinstance(current, openai.RateLimitError):
            code = "MODEL_RATE_LIMITED"
        elif isinstance(current, openai.APIConnectionError):
            code = "MODEL_UNAVAILABLE"
        elif isinstance(current, openai.APIStatusError) and current.status_code in {401, 403}:
            code = "MODEL_AUTH_FAILED"
        elif isinstance(current, openai.APIStatusError) and current.status_code >= 500:
            code = "MODEL_UNAVAILABLE"
        elif type(current).__name__ == "OpenAITimeoutError":
            code = "MODEL_TIMEOUT"
        elif type(current).__name__ == "OpenAIRateLimitError":
            code = "MODEL_RATE_LIMITED"
        elif type(current).__name__ == "OpenAIConnectionError":
            code = "MODEL_UNAVAILABLE"
        elif type(current).__name__ in {"OpenAIAuthenticationError", "OpenAIPermissionDeniedError"}:
            code = "MODEL_AUTH_FAILED"
        if code:
            return code, MODEL_ERROR_MESSAGES[code]
        current = current.__cause__ or current.__context__
    return None
