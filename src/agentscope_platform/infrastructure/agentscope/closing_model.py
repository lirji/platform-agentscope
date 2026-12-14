"""显式关闭当前SDK未向内层传播aclose的HTTP流, 不依赖异步生成器GC."""

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextvars import ContextVar
from copy import copy
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

import httpx
import openai
from agentscope.message import Msg
from agentscope.model import ChatResponse, FinishedReason, OpenAIChatModel
from opentelemetry import metrics

from agentscope_platform.core.model_circuit import ModelCircuit
from agentscope_platform.infrastructure.agentscope.dag_budget_model import dag_budgeted_call
from agentscope_platform.infrastructure.agentscope.diagnostic_model import observed_model_call

_events = metrics.get_meter("agentscope_platform.model").create_counter(
    "agent_model_circuit_events"
)

_closers: ContextVar[list[Callable[[], Awaitable[None]]] | None] = ContextVar(
    "openai_stream_closers", default=None
)


class ClosingOpenAIChatModel(OpenAIChatModel):
    """逐调用保存资源, 同一模型并发时不共享连接/关闭回调."""

    circuit: ModelCircuit | None = None
    diagnostic_input_rate: Decimal | None = None
    diagnostic_output_rate: Decimal | None = None

    def _parse_stream_response(
        self, start_datetime: datetime, response: Any
    ) -> AsyncGenerator[ChatResponse, None]:
        inner = super()._parse_stream_response(start_datetime, response)
        resources = _closers.get()
        if resources is None:
            raise RuntimeError("model stream has no resource owner")
        # HTTP响应在解析generator开始迭代前已经打开, 因此两层都必须显式关闭.
        resources.extend([response.close, inner.aclose])
        return inner

    async def __call__(
        self,
        messages: list[Msg],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        **kwargs: Any,
    ) -> ChatResponse | AsyncGenerator[ChatResponse, None]:
        circuit = self.circuit
        if circuit is None:
            return await self._invoke(messages, tools, tool_choice, **kwargs)
        if "extra_body" in kwargs:
            raise ValueError("gateway routing cannot be overridden")
        route = circuit.select()
        if route is None:
            _events.add(1, {"route": "none", "decision": "rejected"})
            raise RuntimeError("model gateway unavailable")

        def finish(healthy: bool | None) -> None:
            decision = circuit.finish(route, healthy)
            _events.add(
                1, {"route": "standby" if route.standby else "primary", "decision": decision}
            )

        # 在预算预留前确定路由。仅修改本次调用的副本, 避免并发流互相改写别名。
        target = self
        if route.standby:
            target = copy(self)
            target.model = route.model
            target.diagnostic_input_rate = target.diagnostic_output_rate = None
        transient = (openai.APIConnectionError, openai.InternalServerError, httpx.TransportError)
        try:
            result = await target._invoke(messages, tools, tool_choice, **kwargs)
        except BaseException as exc:
            finish(False if isinstance(exc, transient) else None)
            raise
        if isinstance(result, ChatResponse):
            finish(True if result.get("finished_reason") == FinishedReason.COMPLETED else None)
            return result

        async def routed_stream() -> AsyncGenerator[ChatResponse, None]:
            healthy: bool | None = None
            try:
                async for chunk in result:
                    if chunk.is_last and chunk.get("finished_reason") == FinishedReason.COMPLETED:
                        healthy = True
                    yield chunk
            except transient:
                healthy = False
                raise
            finally:
                finish(healthy)
                await result.aclose()

        return routed_stream()

    async def _invoke(
        self,
        messages: list[Msg],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        **kwargs: Any,
    ) -> ChatResponse | AsyncGenerator[ChatResponse, None]:
        limit = cast(OpenAIChatModel.Parameters, self.parameters).max_tokens
        return await dag_budgeted_call(
            self._call_with_resources,
            messages,
            output_limit=limit or 4096,
            tools=tools,
            tool_choice=tool_choice,
            **kwargs,
        )

    async def _call_with_resources(
        self,
        messages: list[Msg],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        **kwargs: Any,
    ) -> ChatResponse | AsyncGenerator[ChatResponse, None]:
        """预算准入之后管理 SDK 资源, 供中央预算适配器复用避免重复扣减。"""
        resources: list[Callable[[], Awaitable[None]]] = []
        token = _closers.set(resources)

        async def close() -> None:
            if resources:
                closer = resources.pop()
                try:
                    await closer()
                finally:
                    # parser关闭异常也不能跳过HTTP响应关闭.
                    await close()

        try:
            result = await observed_model_call(
                super().__call__,
                model=self.model,
                input_rate=self.diagnostic_input_rate,
                output_rate=self.diagnostic_output_rate,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                **kwargs,
            )
        except BaseException:
            await close()
            raise
        finally:
            _closers.reset(token)
        if isinstance(result, ChatResponse):
            await close()
            return result

        async def stream() -> AsyncGenerator[ChatResponse, None]:
            try:
                async for chunk in result:
                    yield chunk
            finally:
                try:
                    await result.aclose()
                finally:
                    await close()

        return stream()
