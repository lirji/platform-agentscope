import logging
from typing import TYPE_CHECKING, Any

from agentscope_platform.application.async_task import runtime_config_digest
from agentscope_platform.application.dag_recovery import (
    DagCheckpointUnavailable,
    DagRecovery,
    fingerprint,
    recovery_scope,
)
from agentscope_platform.application.ports import ProgressSink
from agentscope_platform.application.scoped_memory import bindings, bound
from agentscope_platform.domain.agent import AgentRunRequest, RunContext
from agentscope_platform.domain.async_task import (
    READONLY_TASK_KINDS,
    RECOVERABLE_TASK_KINDS,
    AgentTaskKind,
    AsyncTaskStatus,
)
from agentscope_platform.domain.dag import AgentDagRunRequest, AgentPlanRunRequest, DagPlanKind
from agentscope_platform.domain.dag_checkpoint import DagCheckpoint, DagCheckpointState
from agentscope_platform.infrastructure.http.async_task_client import (
    AsyncTaskGatewayError,
    HttpAsyncTaskClient,
)
from agentscope_platform.infrastructure.security.internal_jwt import InternalJwtVerifier

if TYPE_CHECKING:
    from agentscope_platform.api.app import Container

log = logging.getLogger(__name__)


class ReadOnlyTaskWorker:
    """只执行显式版本化只读kind. 持久化输入替代request闭包, 无确认grant可恢复."""

    def __init__(self, container: "Container", gateway: HttpAsyncTaskClient) -> None:
        self.container = container
        self.gateway = gateway
        self.manager = container.async_task_manager
        self.verifier = InternalJwtVerifier(container.settings)

    async def poll_once(self) -> bool:
        if not self.manager.free_slots:
            return False
        claimed = await self.gateway.claim(self.manager.worker_id)
        if claimed is None:
            return False
        task = claimed.task
        verified = self.verifier.verify_with_expiry(claimed.internal_token)
        if (
            task.kind not in READONLY_TASK_KINDS
            or verified.identity.tenant_id != task.tenant_id
            or verified.identity.user_id != task.user_id
            or verified.identity.scopes != frozenset({"agent"})
        ):
            raise ValueError("invalid durable dispatch authority")
        context = RunContext(
            verified.identity,
            claimed.internal_token,
            claimed.trace_id,
            token_expires_at=verified.expires_at,
            idempotency_key=task.task_id,
        )
        versions = task.input.get("_executionVersions")
        expected = self.container.execution_versions.model_dump(by_alias=True, mode="json")
        if (
            versions != expected
            or task.input.get("_runtimeRevision")
            != self.container.settings.async_task_runtime_revision
            or task.input.get("_runtimeConfigDigest")
            != runtime_config_digest(self.container.settings)
        ):
            await self.gateway.update_status(
                task.task_id,
                AsyncTaskStatus.FAILED,
                result=None,
                error="ASYNC_TASK_EXECUTION_VERSION_MISMATCH",
                worker_id=self.manager.worker_id,
                lease_epoch=task.lease_epoch,
                context=context,
            )
            return True
        payload = {
            key: value
            for key, value in task.input.items()
            if key not in {"_executionVersions", "_runtimeRevision", "_runtimeConfigDigest"}
        }
        kind = AgentTaskKind(
            "agent."
            + task.kind.removeprefix("agent.readonly.").removesuffix(".v1").removesuffix(".v2")
        )

        async def execute_body(progress: ProgressSink) -> Any:
            if kind == AgentTaskKind.RUN:
                return await self.container.agent_service.run_for_async(
                    AgentRunRequest.model_validate(payload),
                    context,
                )
            if kind == AgentTaskKind.DAG:
                return await self.container.dag_service.run(
                    AgentDagRunRequest.model_validate(payload),
                    context,
                    progress,
                )
            plan_kind = {
                AgentTaskKind.DAG_PLAN: DagPlanKind.GENERAL,
                AgentTaskKind.ANALYST: DagPlanKind.ANALYST,
                AgentTaskKind.PROCESS: DagPlanKind.PROCESS,
            }[kind]
            service = (
                self.container.process_planning_service
                if kind == AgentTaskKind.PROCESS
                else self.container.planning_service
            )
            return await service.plan_and_run(
                AgentPlanRunRequest.model_validate(payload),
                context,
                plan_kind,
                progress,
            )

        async def execute(progress: ProgressSink) -> Any:
            source = (
                self.container.dag_service.memory
                if self.container.settings.memory_scopes_enabled
                else None
            )
            if source is None or kind == AgentTaskKind.PROCESS:
                return await resume(progress, {})
            roles = ("assistant",) if kind == AgentTaskKind.RUN else ("worker", "synthesis")
            grants = await bindings(source, context, roles)
            with bound(grants):
                result = await resume(progress, {"memory": grants})
                if grants != await bindings(source, context, roles):
                    raise ValueError("memory authorization changed")
                return result

        async def resume(progress: ProgressSink, extra: dict[str, Any]) -> Any:
            if task.kind not in RECOVERABLE_TASK_KINDS:
                return await execute_body(progress)
            settings = self.container.settings
            if not settings.async_task_dag_recovery_enabled:
                raise ValueError("DAG recovery capability unavailable")
            checkpoint = _TaskCheckpoint(
                self.gateway, task.task_id, self.manager.worker_id, task.lease_epoch, context
            )
            binding = fingerprint(
                {
                    **extra,
                    "taskId": task.task_id,
                    "kind": task.kind,
                    "input": task.input,
                    "tenant": context.identity.tenant_id,
                    "user": context.identity.user_id,
                    "department": context.identity.department,
                    "scopes": sorted(context.identity.scopes),
                }
            )
            recovery = await DagRecovery.open(
                checkpoint,
                binding,
                min(settings.agent_dag_timeout_seconds, settings.async_task_max_runtime_seconds),
            )
            async with recovery_scope(recovery):
                return await execute_body(progress)

        await self.manager.adopt(task, context, execute)
        return True


class _TaskCheckpoint:
    """HTTP适配器绑定当前任务身份/epoch, 应用层不能扩大访问范围。"""

    def __init__(
        self,
        gateway: HttpAsyncTaskClient,
        task_id: str,
        worker_id: str,
        epoch: int,
        context: RunContext,
    ) -> None:
        self.gateway, self.task_id, self.worker_id, self.epoch, self.context = (
            gateway,
            task_id,
            worker_id,
            epoch,
            context,
        )

    async def read(self) -> DagCheckpoint:
        return await self._access()

    async def save(self, revision: int, state: DagCheckpointState) -> DagCheckpoint:
        return await self._access(revision, state)

    async def _access(
        self, revision: int | None = None, state: DagCheckpointState | None = None
    ) -> DagCheckpoint:
        try:
            return await self.gateway.checkpoint(
                self.task_id, self.worker_id, self.epoch, self.context, revision, state
            )
        except AsyncTaskGatewayError as exc:
            if exc.status_code in {409, 503}:
                raise DagCheckpointUnavailable("central checkpoint unavailable") from exc
            raise
