"""Create the production chat model only when the API starts."""

from functools import lru_cache
from contextvars import ContextVar

from src.agent.model_gateway import ModelGatewayConfig, build_model
from src.agent.model_routing import reset_breakers


active_model_profile: ContextVar[str | None] = ContextVar("active_model_profile", default=None)


@lru_cache(maxsize=10)
def _cached_llm(profile: str | None):
    return build_model(ModelGatewayConfig.from_env(profile))


def get_llm(profile: str | None = None):
    return _cached_llm(profile or active_model_profile.get())


def _clear_models():
    from src.agent.exact_cache import clear_exact_cache
    clear_exact_cache()
    _cached_llm.cache_clear()
    reset_breakers()


get_llm.cache_clear = _clear_models
