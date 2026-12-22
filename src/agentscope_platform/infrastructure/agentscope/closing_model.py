"""显式关闭当前SDK未向内层传播aclose的HTTP流, 不依赖异步生成器GC."""

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextvars import ContextVar
from copy import copy
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

import httpx
import openai
from agentscope.credential import OpenAICredential
from agentscope.message import Msg
from agentscope.model import ChatResponse, FinishedReason, OpenAIChatModel
from opentelemetry import metrics, trace

from agentscope_platform.core.model_circuit import ModelCircuit
from agentscope_platform.core.nexus import NexusBindings
from agentscope_platform.infrastructure.agentscope.dag_budget_model import dag_budgeted_call
from agentscope_platform.infrastructure.agentscope.diagnostic_model import observed_model_call
from agentscope_platform.infrastructure.agentscope.nexus_call import NexusCall

_events = metrics.get_meter("agentscope_platform.model").create_counter(
    "agent_model_circuit_events"
)

_closers: ContextVar[list[Callable[[], Awaitable[None]]] | None] = ContextVar(
    "openai_stream_closers", default=None
)


class ClosingOpenAIChatModel(OpenAIChatModel):
    """逐调用保存资源, 同一模型并发时不共享连接/关闭回调."""

    nexus: NexusBindings | None = None
    nexus_alias: str | None = None
    nexus_event_dir: str = ""
    nexus_call: NexusCall | None = None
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
        if self.nexus is not None:
            if any(
                key in kwargs
                for key in (
                    "extra_headers",
                    "extra_body",
                    "max_tokens",
                    "max_completion_tokens",
                    "model",
                )
            ):
                raise ValueError("Nexus routing and budget overrides are forbidden")
            # 并行 DAG 和异步流均只持有本次调用的副本, 凭据和请求头不写入共享模型。
            key, headers = self.nexus.resolve(self.nexus_alias or self.model)
            target = copy(self)
            target.nexus = None
            target.credential = OpenAICredential(
                api_key=key, base_url=cast(OpenAICredential, self.credential).base_url
            )
            target.client_kwargs = {**(self.client_kwargs or {}), "default_headers": headers}
            call = NexusCall(self.nexus_event_dir, self.nexus_alias or self.model, headers)
            target.nexus_call = call
            base = str(cast(OpenAICredential, self.credential).base_url)
            supplied = (self.client_kwargs or {}).get("http_client")
            try:
                response = await target(messages, tools=tools, tool_choice=tool_choice, **kwargs)
            except Exception as error:
                await call.recover(base, key, error, supplied)
                raise
            if isinstance(response, ChatResponse):
                await call.received(response)
                return response

            async def observed() -> AsyncGenerator[ChatResponse, None]:
                try:
                    async for chunk in response:
                        if chunk.is_last:
                            await call.received(chunk)
                        yield chunk
                except Exception as error:
                    await call.recover(base, key, error, supplied)
                    raise
                finally:
                    await response.aclose()

            return observed()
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
        if (
            self.client_kwargs
            and "default_headers" in self.client_kwargs
            and "http_client" not in self.client_kwargs
        ):
            # 每次调用独立所有权。先关闭流再关闭客户端, 避免事件循环结束后由 SDK 回收。
            async def receipt(response: httpx.Response) -> None:
                if self.nexus_call:
                    self.nexus_call.record_headers(response.headers)
                request_id = response.headers.get("X-Request-Id", "")
                if len(request_id) == 36:
                    trace.get_current_span().add_event(
                        "nexus.inference",
                        attributes={
                            "nexus.request": request_id,
                            "nexus.project": response.headers.get("X-Nexus-Project", ""),
                            "nexus.revision": response.headers.get("X-Route-Revision", ""),
                            "nexus.model": response.headers.get("X-Nexus-Model", "")[:128],
                        },
                    )

            client = httpx.AsyncClient(
                trust_env=False, follow_redirects=False, event_hooks={"response": [receipt]}
            )
            self.client_kwargs["http_client"] = client
            resources.append(client.aclose)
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
            if self.nexus_call:
                await self.nexus_call.start()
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
