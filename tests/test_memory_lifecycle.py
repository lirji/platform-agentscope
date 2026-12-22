"""离线冻结标签、任务租约、恢复和跨角色边界。"""

import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from agentscope_platform.application.chat_memory import (
    ChatMemoryService,
    ChatRequest,
    MemoryConflict,
    Profile,
)
from agentscope_platform.application.dag import AgentDagApplicationService
from agentscope_platform.application.dag_diagnostics import diagnostic_task_scope
from agentscope_platform.application.dag_recovery import DagRecovery, fingerprint
from agentscope_platform.application.memory_relations import relation
from agentscope_platform.application.scoped_memory import Scoped, attach, bindings, bound
from test_dag_optimization import RecordingRunner, Synthesis, request
from test_dag_recovery import MemoryCheckpoint
from test_memory_extensions import Generator, Store
from test_runner import context

CASES = json.loads(Path("eval/baseline/memory-lifecycle.json").read_text())


@pytest.mark.parametrize(("query", "fact", "label"), CASES["relations"])
def test_labeled_relations(query, fact, label):
    assert relation(query, fact, 0.75) == label


class Source:
    generation = 1
    authorized = True

    def __init__(self):
        self.keys = []

    async def scoped(self, ctx, role, key):
        self.keys.append((role, key))
        return Scoped(
            tenantId="acme",
            userId="alice",
            generation=self.generation,
            recordIds=[7],
            versions=[1],
            facts=[role + "-private"],
        )

    async def recall(self, ctx):
        return Profile(
            tenantId="acme",
            userId="alice",
            enabled=True,
            generation=self.generation,
            autoExtract=False,
            recordIds=[42],
            versions=[3],
            facts=["tea"],
        )

    async def used(self, ctx, generation, ids, versions):
        assert (generation, ids, versions) == (self.generation, [42], [3])
        return self.authorized


async def test_session_references_are_selected_only_and_rechecked():
    source, gen, store = Source(), Generator("unused"), Store()
    service = ChatMemoryService(store, gen, source, 10, auto_extract=True, scopes=source)
    message = ChatRequest(chatId="session1", message="hello")
    result = await service.chat(message, context())
    assert result.references == [42, 7]
    assert len(gen.calls) == 1 and gen.calls[0]["profile"] == ["tea", "session-private"]
    assert source.keys == [("session", "session1")] * 2
    assert not hasattr(store, "history")
    source.authorized = False
    with pytest.raises(MemoryConflict):
        await service.chat(message, context())
    assert len(gen.calls) == 1


async def test_dag_private_roles_are_isolated_and_not_added_to_goal():
    source, runner, synthesis = Source(), RecordingRunner(), Synthesis()
    dag = AgentDagApplicationService(runner, optimized=True, synthesizer=synthesis, memory=source)
    result = await dag.run(request(), replace(context(), chat_memory='{"profile":[]}'))
    assert all(
        "worker-private" in c.chat_memory and "synthesis-private" not in c.chat_memory
        for _, c in runner.calls
    )
    assert "synthesis-private" in synthesis.inputs[0][1]
    assert "worker-private" not in synthesis.inputs[0][1]
    assert "-private" not in result.model_dump_json()


async def test_recovery_rejects_revoked_grant_and_task_ends_with_lease():
    source, ctx, checkpoint = Source(), context(), MemoryCheckpoint()
    roles = ("worker", "synthesis")
    with diagnostic_task_scope("central", 1, time.monotonic() + 30):
        grants = await bindings(source, ctx, roles)
        await DagRecovery.open(checkpoint, fingerprint(grants), 30)
        with bound(grants):
            assert "worker-private" in (await attach(source, ctx, "worker")).chat_memory
            source.generation += 1
            with pytest.raises(ValueError, match="authorization changed"):
                await attach(source, ctx, "worker")
    with diagnostic_task_scope("central", 2, time.monotonic() + 30):
        with pytest.raises(ValueError, match="binding mismatch"):
            await DagRecovery.open(checkpoint, fingerprint(await bindings(source, ctx, roles)), 30)
    assert await attach(source, ctx, "worker") is ctx
    assert all(key == "central" for _, key in source.keys)


def test_enabling_memory_changes_durable_execution_digest():
    from agentscope_platform.application.async_task import runtime_config_digest
    from test_api import settings

    cfg = settings(memory_profile_url="http://java", memory_scopes_enabled=True)
    before = runtime_config_digest(cfg)
    cfg.memory_scopes_enabled = False
    assert runtime_config_digest(cfg) != before


def test_replay_synthetic_gateway_results_without_model_calls():
    from agentscope_platform.application.memory_extraction import verified_facts

    replay = json.loads(Path("eval/baseline/memory-lifecycle-results.json").read_text())
    for (message, expected), row in zip(CASES["extraction"], replay["extraction"], strict=True):
        facts = verified_facts(message, json.dumps(row["result"], ensure_ascii=False))
        assert [f.text for f in facts] == expected
    for (query, fact, label), cosine in zip(CASES["relations"], replay["pairCosine"], strict=True):
        assert relation(query, fact, cosine) == label


@pytest.mark.parametrize(
    "query,fact,label",
    [
        ("我的时区是Asia/Taipei", "我的时区是UTC", "conflict"),
        ("默认币种为人民币", "默认币种为美元", "conflict"),
        ("曾经默认币种为美元", "默认币种为人民币", "related"),
        ("我不喜欢咖啡", "我不喜欢茶", "coexist"),
        ("不要用英语回答", "使用英文回复", "conflict"),
        ("请使用法语回答", "使用法语回复", "duplicate"),
    ],
)
def test_current_settings(query, fact, label):
    assert relation(query, fact, 0.9) == label
