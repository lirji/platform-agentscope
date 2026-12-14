"""服务端角色授权只在本次执行中有效, 检查点绑定版本而不保存画像。"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from agentscope_platform.application.dag_diagnostics import current_task_id
from agentscope_platform.domain.agent import RunContext


class Scoped(BaseModel):
    model_config = ConfigDict(strict=True)
    tenant: str = Field(alias="tenantId")
    user: str = Field(alias="userId")
    generation: int
    ids: list[int] = Field(alias="recordIds", max_length=12)
    versions: list[int] = Field(max_length=12)
    facts: list[str] = Field(max_length=12)

    def binding(self) -> tuple[int, list[int], list[int]]:
        return self.generation, self.ids, self.versions


class Source(Protocol):
    async def scoped(self, context: RunContext, role: str, key: str) -> Scoped: ...


type Bindings = dict[str, tuple[int, list[int], list[int]]]
_expected: ContextVar[Bindings | None] = ContextVar("memory_grants", default=None)


@contextmanager
def bound(grants: Bindings) -> Iterator[None]:
    token = _expected.set(grants)
    try:
        yield
    finally:
        _expected.reset(token)


async def bindings(source: Source, context: RunContext, roles: tuple[str, ...]) -> Bindings:
    return {
        role: (await source.scoped(context, role, current_task_id() or "")).binding()
        for role in roles
    }


async def attach(source: Source | None, context: RunContext, role: str) -> RunContext:
    """角色记忆仅供显式记忆会话和受调度的只读任务使用。"""
    task = current_task_id()
    if source is None or (context.chat_memory is None and not task):
        return context
    grant = await source.scoped(context, role, task or "")
    expected = _expected.get()
    if expected is not None and grant.binding() != expected.get(role):
        raise ValueError("memory authorization changed")
    if not grant.facts:
        return context
    memory = json.loads(context.chat_memory or "{}")
    memory["roleFacts"] = []
    for fact in grant.facts:
        if len(json.dumps([*memory["roleFacts"], fact], ensure_ascii=False).encode()) <= 4096:
            memory["roleFacts"].append(fact)
    return replace(
        context,
        chat_memory=json.dumps(memory, ensure_ascii=False),
        confirmation_grants=(),
        allowed_tools=context.allowed_tools or frozenset(),
    )
