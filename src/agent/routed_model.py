"""保留 LangChain 工具绑定与回调，只在单次 OpenAI 模型调用处选择已校验的客户端。"""

from contextlib import aclosing, closing, nullcontext

from langchain_openai import ChatOpenAI
from pydantic import PrivateAttr

from src.agent.model_routing import RouteCall, RouteUnavailable
from src.agent.physical_transport import active_metered_run


class RoutedChatOpenAI(ChatOpenAI):
    """两个客户端独立构造凭据、请求和计量；不复制主请求的 HTTP 头到备用端。"""

    _profile: str = PrivateAttr()
    _backup_name: str | None = PrivateAttr(default=None)
    _backup: ChatOpenAI | None = PrivateAttr(default=None)

    def configure_route(self, profile, backup_name, backup):
        self._profile = profile
        self._backup_name = backup_name
        self._backup = backup
        return self

    def _attempts(self, messages, stop, kwargs):
        run = active_metered_run.get()
        # 非聊天场景（例如计划草案）仍按原请求发送，不能自动切换供应商。
        if run is None or run.routing is None:
            yield nullcontext(False)
            return
        # 不接受调用方改写计量模型、凭据或底层 SDK 发送选项。
        if set(kwargs) & {"model", "extra_body", "extra_headers", "extra_query", "max_retries"}:
            raise RouteUnavailable("禁止覆盖已校验的模型请求参数")
        fallback = None
        if self._backup is not None and self._compatible(messages, stop, kwargs):
            fallback = self._backup_name
        call = RouteCall(run.routing, run.run_id, self._profile, fallback)
        # 只有 attempt 确认尚未输出、允许切换并抑制了明确的拒绝时才到第二次。
        yield call.attempt()
        yield call.attempt()

    def _compatible(self, messages, stop, kwargs):
        """配置声明之外，再比较本次实际请求，禁止回放托管工具和有状态协议。"""
        primary = self._get_request_payload(messages, stop=stop, **kwargs)
        if ("messages" not in primary or primary.get("store")
                or any(not isinstance(tool, dict) or tool.get("type") != "function"
                       for tool in primary.get("tools") or [])):
            return False
        backup = self._backup._get_request_payload(messages, stop=stop, **kwargs)
        # 不同模型家族可能会改写 system 角色、采样参数或改用 Responses。
        return (primary.get("model") == self.model_name
                and backup == {**primary, "model": self._backup.model_name})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        for attempt in self._attempts(messages, stop, kwargs):
            with attempt as backup:
                client = self._backup if backup else super()
                return client._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        for attempt in self._attempts(messages, stop, kwargs):
            with attempt as backup:
                client = self._backup if backup else super()
                return await client._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        for attempt in self._attempts(messages, stop, kwargs):
            with attempt as backup:
                client = self._backup if backup else super()
                stream = client._stream(messages, stop=stop, run_manager=run_manager, **kwargs)
                with closing(stream):
                    for chunk in stream:
                        _seal_stream()
                        yield chunk
                return

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        for attempt in self._attempts(messages, stop, kwargs):
            with attempt as backup:
                client = self._backup if backup else super()
                stream = client._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
                async with aclosing(stream):
                    async for chunk in stream:
                        _seal_stream()
                        yield chunk
                return


def _seal_stream():
    """首块可能只有角色、工具参数或计量信息，一并视为已交付。"""
    run = active_metered_run.get()
    if run is not None and run.routing is not None:
        run.routing.seal()
