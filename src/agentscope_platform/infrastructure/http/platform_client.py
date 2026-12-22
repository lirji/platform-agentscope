import hashlib
import hmac
import time
from typing import Any
from urllib.parse import quote

import httpx
from opentelemetry import trace
from pydantic import BaseModel

from agentscope_platform.application.chat_memory import MemoryUnavailable, Profile, Proposal, Usage
from agentscope_platform.application.memory_extraction import ExtractedFact
from agentscope_platform.application.scoped_memory import Scoped
from agentscope_platform.core.config import Settings
from agentscope_platform.core.deadline import outbound_deadline_epoch_ms
from agentscope_platform.domain.agent import RunContext
from agentscope_platform.domain.workflow import RefundDispatchRequest, RefundReceiptRequest
from agentscope_platform.infrastructure.http.models import (
    AnalyticsSqlPlanReply,
    AnalyticsSqlReply,
    AnalyticsTableSchemaReply,
    AnalyticsTablesReply,
    KnowledgeQueryReply,
    OrderView,
    WorkflowInstanceReply,
    WorkflowStartReply,
    WorkflowTasksReply,
    WorkflowTaskView,
)
from agentscope_platform.infrastructure.http.resilience import (
    DependencyCallRejected,
    DependencyGuardRegistry,
    httpx_limits,
)
from agentscope_platform.infrastructure.http.tool_span import record_order


class PlatformServiceError(RuntimeError):
    def __init__(self, service: str, status_code: int | None, message: str) -> None:
        super().__init__(message)
        self.service = service
        self.status_code = status_code


class PlatformClient:
    """Tenant-aware client for tools backed by retained Java services."""

    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        guards: DependencyGuardRegistry | None = None,
    ) -> None:
        if client is not None and transport is not None:
            raise ValueError("client and transport are mutually exclusive")
        self._settings = settings
        self._timeout = httpx.Timeout(
            connect=settings.http_connect_timeout_seconds,
            read=settings.http_read_timeout_seconds,
            write=settings.http_read_timeout_seconds,
            pool=settings.http_connect_timeout_seconds,
        )
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=self._timeout,
            transport=transport,
            limits=httpx_limits(settings),
        )
        self._guards = guards or DependencyGuardRegistry(settings)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def recall(self, context: RunContext) -> Profile:
        """画像归属来自转发的内部 JWT, 不接收用户传入的身份参数。"""
        url = self._settings.memory_profile_url.rstrip("/") + "/internal/agent-memory"
        try:
            if self._settings.memory_qdrant_url:
                url += "/index-pool" if self._settings.memory_index_read else "/pool"
            return await self._get("conversation", url, context, Profile)
        except PlatformServiceError as exc:
            raise MemoryUnavailable from exc

    async def scoped(self, context: RunContext, role: str, key: str) -> Scoped:
        """调度器签名绑定本轮 JWT, 任务号不能从公网请求体透传。"""
        secret = self._settings.internal_jwt_secret.get_secret_value()
        if not secret or not context.internal_token or not self._settings.memory_scopes_enabled:
            raise MemoryUnavailable
        timestamp = int(time.time())
        message = f"memory-scope-v1\n{timestamp}\n{role}\n{key}\n{context.internal_token}"
        signature = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
        url = self._settings.memory_profile_url.rstrip("/") + "/internal/agent-memory/scoped"
        try:
            result = await self._post(
                "conversation",
                url,
                {"role": role, "key": key, "timestamp": timestamp, "signature": signature},
                context,
                Scoped,
            )
        except PlatformServiceError as exc:
            raise MemoryUnavailable from exc
        if (result.tenant, result.user) != (
            context.identity.tenant_id,
            context.identity.user_id,
        ) or not (len(result.ids) == len(result.versions) == len(result.facts)):
            raise MemoryUnavailable
        return result

    async def used(
        self, context: RunContext, generation: int, ids: list[int], versions: list[int]
    ) -> bool:
        url = self._settings.memory_profile_url.rstrip("/") + "/internal/agent-memory/used"
        try:
            return (
                await self._post(
                    "conversation",
                    url,
                    {"generation": generation, "recordIds": ids, "versions": versions},
                    context,
                    Usage,
                )
            ).valid
        except PlatformServiceError as exc:
            raise MemoryUnavailable from exc

    async def propose_batch(
        self, context: RunContext, chat_id: str, facts: list[ExtractedFact], generation: int
    ) -> Proposal:
        """一次提交已核验的候选。网络结果未知时禁止改走单条写入。"""
        url = self._settings.memory_profile_url.rstrip("/") + "/internal/agent-memory/batch"
        try:
            return await self._post(
                "conversation",
                url,
                {
                    "chatId": chat_id,
                    "generation": generation,
                    "facts": [f.model_dump() for f in facts],
                },
                context,
                Proposal,
            )
        except PlatformServiceError as exc:
            raise MemoryUnavailable from exc

    async def propose(
        self, context: RunContext, chat_id: str, text: str, generation: int
    ) -> Proposal:
        """不自动重试候选写入, 避免结果未知时再次提交。"""
        url = self._settings.memory_profile_url.rstrip("/") + "/internal/agent-memory"
        try:
            return await self._post(
                "conversation",
                url,
                {"chatId": chat_id, "text": text, "generation": generation},
                context,
                Proposal,
            )
        except PlatformServiceError as exc:
            raise MemoryUnavailable from exc

    async def query_knowledge(
        self,
        query: str,
        top_k: int,
        min_score: float,
        category: str | None,
        context: RunContext,
    ) -> KnowledgeQueryReply:
        return await self._post(
            "knowledge-service",
            f"{self._settings.knowledge_base_url.rstrip('/')}/rag/query",
            {
                "query": query,
                "topK": top_k,
                "minScore": min_score,
                "category": category,
            },
            context,
            KnowledgeQueryReply,
        )

    async def get_order(self, order_no: str, context: RunContext) -> OrderView | None:
        encoded = quote(order_no, safe="")
        try:
            return await self._get(
                "order-service",
                f"{self._settings.order_base_url.rstrip('/')}/orders/{encoded}",
                context,
                OrderView,
            )
        except PlatformServiceError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def list_analytics_tables(self, context: RunContext) -> AnalyticsTablesReply:
        return await self._get(
            "analytics-service",
            f"{self._settings.analytics_base_url.rstrip('/')}/analytics/schema/tables",
            context,
            AnalyticsTablesReply,
        )

    async def describe_analytics_table(
        self,
        table: str,
        context: RunContext,
    ) -> AnalyticsTableSchemaReply | None:
        encoded = quote(table, safe="")
        try:
            return await self._get(
                "analytics-service",
                f"{self._settings.analytics_base_url.rstrip('/')}/analytics/schema/tables/{encoded}",
                context,
                AnalyticsTableSchemaReply,
            )
        except PlatformServiceError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def query_analytics(
        self,
        question: str,
        context: RunContext,
    ) -> AnalyticsSqlReply:
        return await self._post(
            "analytics-service",
            f"{self._settings.analytics_base_url.rstrip('/')}/analytics/sql",
            {"question": question},
            context,
            AnalyticsSqlReply,
        )

    async def execute_analytics_plan(
        self,
        question: str,
        sql: str,
        context: RunContext,
    ) -> AnalyticsSqlPlanReply:
        return await self._post(
            "analytics-service",
            f"{self._settings.analytics_base_url.rstrip('/')}/analytics/sql/plans/execute",
            {"question": question, "sql": sql},
            context,
            AnalyticsSqlPlanReply,
        )

    async def get_workflow_instance(
        self,
        instance_id: str,
        context: RunContext,
    ) -> WorkflowInstanceReply | None:
        encoded = quote(instance_id, safe="")
        try:
            return await self._get(
                "workflow-service",
                f"{self._settings.workflow_base_url.rstrip('/')}/workflow/instances/{encoded}",
                context,
                WorkflowInstanceReply,
            )
        except PlatformServiceError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def refund_receipt(
        self, *, message: str, chat_id: str, dedupe_id: str, context: RunContext
    ) -> WorkflowStartReply | None:
        """只查询原请求的提交回执; 空结果不能证明原写操作未提交。"""
        try:
            return await self._post(
                "workflow-service",
                f"{self._settings.workflow_base_url.rstrip('/')}/workflow/refund/receipt",
                RefundReceiptRequest(
                    message=message, chatId=chat_id, dedupeId=dedupe_id
                ).model_dump(by_alias=True, exclude_none=True),
                context,
                WorkflowStartReply,
            )
        except PlatformServiceError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def dispatch_refund(
        self, *, message: str, dedupe_id: str, context: RunContext
    ) -> WorkflowStartReply:
        """已消费确认后委托给工作流执行器。只签原始身份和规范化诉求, 不转发确认令牌。"""
        grant = context.confirmation_for("refund_start", {"message": message})
        identity = context.identity
        if (
            not self._settings.agent_refund_dispatch_enabled
            or grant is None
            or context.token_expires_at is None
            or not context.internal_token
            or "agent" not in identity.scopes
        ):
            raise PlatformServiceError("workflow-service", 403, "refund dispatch not authorized")
        now = int(time.time())
        expiry = min(
            int(grant.expires_at.timestamp()), int(context.token_expires_at.timestamp()), now + 300
        )
        if expiry <= now:
            raise PlatformServiceError(
                "workflow-service", 403, "refund dispatch authorization expired"
            )
        # 与 WorkflowService.sha256 的 UTF-8 四字节长度前缀相同。签名绑定部门和完整键。
        digest = hashlib.sha256()
        for value in (
            identity.tenant_id,
            identity.user_id,
            identity.department or "",
            message.strip(),
        ):
            data = value.encode()
            digest.update(len(data).to_bytes(4, "big"))
            digest.update(data)
        envelope = f"{expiry}\n{dedupe_id}\nrefund.dispatch.v1\n{digest.hexdigest()}"
        proof = hmac.digest(
            self._settings.refund_dispatch_secret.get_secret_value().encode(),
            envelope.encode(),
            "sha256",
        ).hex()
        request = RefundDispatchRequest(
            message=message.strip(), dedupeId=dedupe_id, expiresAt=expiry, proof="v1=" + proof
        )
        return await self._post(
            "workflow-service",
            f"{self._settings.workflow_base_url.rstrip('/')}/workflow/refund/dispatch",
            request.model_dump(by_alias=True),
            context,
            WorkflowStartReply,
        )

    async def start_refund(
        self,
        *,
        message: str,
        chat_id: str,
        dedupe_id: str,
        context: RunContext,
    ) -> WorkflowStartReply:
        return await self._post(
            "workflow-service",
            f"{self._settings.workflow_base_url.rstrip('/')}/workflow/refund/start",
            {
                "message": message,
                "chatId": chat_id,
                "dedupeId": dedupe_id,
            },
            context,
            WorkflowStartReply,
        )

    async def list_workflow_tasks(
        self,
        context: RunContext,
    ) -> list[WorkflowTaskView]:
        reply = await self._get(
            "workflow-service",
            f"{self._settings.workflow_base_url.rstrip('/')}/workflow/tasks",
            context,
            WorkflowTasksReply,
        )
        return reply.root

    async def _post[ResponseT: BaseModel](
        self,
        service: str,
        url: str,
        payload: dict[str, Any],
        context: RunContext,
        response_type: type[ResponseT],
    ) -> ResponseT:
        return await self._request(
            service,
            "POST",
            url,
            context,
            response_type,
            payload,
        )

    async def _get[ResponseT: BaseModel](
        self,
        service: str,
        url: str,
        context: RunContext,
        response_type: type[ResponseT],
    ) -> ResponseT:
        return await self._request(
            service,
            "GET",
            url,
            context,
            response_type,
        )

    async def _request[ResponseT: BaseModel](
        self,
        service: str,
        method: str,
        url: str,
        context: RunContext,
        response_type: type[ResponseT],
        payload: dict[str, Any] | None = None,
    ) -> ResponseT:
        headers = {
            "X-Trace-Id": context.trace_id,
            "X-Request-Deadline-Ms": str(
                outbound_deadline_epoch_ms(self._settings.http_read_timeout_seconds)
            ),
        }
        if context.internal_token:
            headers[self._settings.internal_jwt_header] = context.internal_token

        # 工具名只取内部固定服务枚举。异常文本可能包含完整 URL, 禁止自动记录。
        with trace.get_tracer(__name__).start_as_current_span(
            "tool." + service, record_exception=False, set_status_on_exception=False
        ) as span:
            start, clock = time.time_ns() // 1_000_000, time.monotonic_ns()
            response = None
            try:
                response = await self._guards.for_dependency(service).execute(
                    lambda: self._client.request(
                        method,
                        url,
                        json=payload,
                        headers=headers,
                    ),
                    timeout_seconds=self._settings.http_read_timeout_seconds,
                    response_failed=lambda item: item.status_code >= 500,
                )
            except DependencyCallRejected as exc:
                raise PlatformServiceError(
                    service,
                    None,
                    f"{service} unavailable ({exc.reason})",
                ) from exc
            except httpx.HTTPError as exc:
                raise PlatformServiceError(service, None, f"{service} unavailable") from exc
            finally:
                if response is None or response.is_error:
                    span.set_status(trace.StatusCode.ERROR)
                if service == "order-service":
                    await record_order(
                        self._settings.nexus_event_dir, context, response, start, clock
                    )

        if response.is_error:
            raise PlatformServiceError(
                service,
                response.status_code,
                f"{service} returned HTTP {response.status_code}",
            )
        try:
            return response_type.model_validate(response.json())
        except (ValueError, TypeError) as exc:
            raise PlatformServiceError(
                service,
                response.status_code,
                f"invalid {service} response",
            ) from exc
