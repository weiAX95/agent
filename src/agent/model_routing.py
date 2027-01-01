"""聊天 Run 的选路决策。仅共享上游健康度，档位选择永远不跨请求。"""

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import contextmanager
from threading import Event, Lock

import httpx
import openai

from src.agent.physical_transport import UpstreamConnectTimeout
from src.agent.route_breaker import CircuitBreaker

logger = logging.getLogger(__name__)
_breakers: dict[str, CircuitBreaker] = {}
_registry_lock = Lock()


def breaker_for(profile: str) -> CircuitBreaker:
    """同步记忆、异步主图及其它档位的备用调用共享同一个上游的健康度。"""
    with _registry_lock:
        if profile not in _breakers:
            _breakers[profile] = CircuitBreaker()
        return _breakers[profile]


def reset_breakers() -> None:
    """只在应用生命周期结束后清理，避免重建客户端时沿用已撤销的档位。"""
    with _registry_lock:
        _breakers.clear()


class RouteUnavailable(RuntimeError):
    """没有合适的候选，或本轮已固定的档位无法继续服务。"""


class RunRoute:
    """一次 Run 只能由首次独占的模型调用决定是否改变档位。"""

    def __init__(self, requested: str, check_active: Callable[[], None]):
        self.requested = requested
        self._check_run = check_active
        self._revoked = Event()
        self._lock = Lock()
        self._selected = requested
        self._calls = 0
        self._sealed = False

    def revoke(self):
        """取消协程并不会停止 to_thread 中的同步模型，禁止这些线程继续选路。"""
        self._revoked.set()

    def check_active(self):
        if self._revoked.is_set():
            raise asyncio.CancelledError
        self._check_run()

    def seal(self):
        """即使输出由其它节点产生，向客户端发送首个片段前也须禁止切换。"""
        with self._lock:
            self._sealed = True

    def begin(self, profile: str) -> str:
        self.check_active()
        with self._lock:
            if profile != self.requested:
                raise RouteUnavailable("模型与本轮请求档位不一致")
            self._calls += 1
            return self._selected

    def switch(self, fallback: str | None) -> bool:
        self.check_active()
        with self._lock:
            if (not fallback or self._sealed or self._calls != 1
                    or self._selected != self.requested):
                return False
            self._selected = fallback
            self._sealed = True
            return True


def _failure(exc: Exception) -> tuple[str, str | None]:
    """只允许明确未连接或供应商明确拒绝的情形切换，不重发结果未知的请求。"""
    # LangChain 会包装 SDK 异常。只跟随显式 cause，不从无关的历史 context 中推断。
    current = exc
    for _ in range(5):
        if isinstance(current, openai.APIStatusError):
            if "gateway_call_id" not in current.response.extensions:
                return "neutral", None
            status = current.status_code
            if status in (429, 503):
                try:
                    body = current.response.json()
                except (ValueError, httpx.ResponseNotRead):
                    body = None
                # 带有计量或部分结果的响应不属于明确拒绝。
                if (isinstance(body, dict) and isinstance(body.get("error"), dict)
                        and set(body) <= {"error", "request_id", "id"}
                        and current.response.headers.get("x-should-retry", "").lower() != "false"):
                    return "failure", f"http_{status}"
                return "failure", None
            return ("failure" if status >= 500 else "neutral"), None
        if isinstance(current, openai.APIConnectionError):
            # 读写超时、断流、证书及身份验证异常都不能据此重发。
            if isinstance(current.__cause__, UpstreamConnectTimeout):
                return "failure", "connect_timeout"
            if isinstance(current.__cause__, httpx.ConnectTimeout):
                return "neutral", None
            if isinstance(current.__cause__, httpx.TransportError):
                return "failure", None
        if isinstance(current, httpx.TransportError):
            return "failure", None
        if current.__cause__ is None:
            break
        current = current.__cause__
    return "neutral", None


class RouteCall:
    """一个逻辑模型调用，至多两次物理发送；许可覆盖整个响应流。"""

    def __init__(self, route: RunRoute, run_id, profile: str, fallback: str | None):
        self.route = route
        self.run_id = run_id
        self.profile = profile
        self.fallback = fallback
        self.selected = route.begin(profile)
        self.reason = "requested" if self.selected == profile else "pinned"
        if self.selected not in (profile, fallback):
            raise RouteUnavailable("本次调用与已选备用档位不兼容")

    def _log(self, target, result, started):
        health = breaker_for(target).snapshot()
        logger.info(
            "model_route run_id=%s requested=%s selected=%s reason=%s outcome=%s "
            "circuit=%s failures=%d duration_ms=%d",
            self.run_id, self.profile, target, self.reason, result,
            health["state"], health["failures"], int((time.monotonic() - started) * 1000),
        )

    def _switch(self, reason: str) -> bool:
        if not self.route.switch(self.fallback):
            return False
        self.selected = self.fallback
        self.reason = reason
        return True

    @contextmanager
    def attempt(self):
        """返回是否使用备用客户端。仅在已成功切换时吞掉首个可重试异常。"""
        self.route.check_active()
        started = time.monotonic()
        permit = breaker_for(self.selected).acquire()
        if permit is None:
            self._log(self.selected, "blocked", started)
            if not self._switch("circuit_open"):
                raise RouteUnavailable("本轮可用模型已熔断")
            permit = breaker_for(self.selected).acquire()
            if permit is None:
                self._log(self.selected, "blocked", started)
                raise RouteUnavailable("备用模型已熔断")

        target = self.selected
        outcome, reason = "neutral", None
        try:
            yield target != self.profile
            outcome = "success"
        except Exception as exc:
            outcome, reason = _failure(exc)
            if not reason:
                raise
            # 检查与修改在同一把锁内；第二个调用进入或已输出时保留原异常。
            if not self.route.switch(self.fallback):
                raise
        finally:
            permit.finish(outcome)
            self._log(target, outcome, started)
        if reason:
            self.selected = self.fallback
            self.reason = reason
