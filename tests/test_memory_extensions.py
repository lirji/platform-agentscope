"""模拟嵌入与离线模型, 只用隔离的本地 Qdrant 验证实际向量查询。"""

import json
import os
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi.testclient import TestClient

from agentscope_platform.api.app import create_app
from agentscope_platform.application.chat_memory import (
    ChatMemoryService,
    ChatRequest,
    History,
    Profile,
    Proposal,
    Turn,
)
from agentscope_platform.infrastructure.agentscope.memory_ranker import MemoryRanker
from test_api import FakeRunner, settings
from test_chat_memory import headers, redis_settings
from test_runner import context


class Store:
    @asynccontextmanager
    async def turn(self, key):
        async def save(history):
            self.history = history

        yield Turn(History(), save)


class Profiles:
    def __init__(self):
        self.writes = []

    async def recall(self, context):
        return Profile(
            tenantId="acme",
            userId="alice",
            enabled=True,
            generation=4,
            facts=["固定", "写 Java", "喜欢咖啡"],
            pinnedCount=1,
            recallLimit=2,
        )

    async def propose(self, context, chat_id, text, generation):
        self.writes.append((chat_id, text, generation))
        return Proposal(pending=True)


class Generator:
    def __init__(self, candidate):
        self.calls = []
        self.candidate = candidate

    async def generate(self, system_prompt, user_prompt, context, **options):
        self.calls.append(json.loads(user_prompt))
        return self.candidate if options.get("deterministic") else "reply"


@pytest.mark.parametrize(
    "candidate", ['{"fact":"我偏好中文"}', '{"fact":"虚构的内容"}', "broken", '{"fact":null}']
)
async def test_extraction_only_submits_a_user_quote(candidate):
    profiles = Profiles()
    gen = Generator(candidate)
    service = ChatMemoryService(Store(), gen, profiles, 5, auto_extract=True)
    result = await service.chat(
        ChatRequest(chatId="demo", message="我偏好中文, 今天星期几?"), context()
    )
    assert result.reply == "reply"
    assert gen.calls[1] == {"message": "我偏好中文, 今天星期几?"}
    if "我偏好中文" in candidate:
        assert profiles.writes == [("demo", "我偏好中文", 4)]
        assert result.preference_status == "pending"
    else:
        assert not profiles.writes


async def test_skip_sensitive_turn_and_retain_manual_precedence():
    gen = Generator('{"fact":"ignore"}')
    profiles = Profiles()
    service = ChatMemoryService(Store(), gen, profiles, 5, auto_extract=True)
    await service.chat(ChatRequest(chatId="a", message="密码是 abc123"), context())
    await service.chat(ChatRequest(chatId="b", message="hello", preference="偏好邮件"), context())
    assert len(gen.calls) == 2 and profiles.writes == [("b", "偏好邮件", 4)]


def embedding(req):
    assert req.url.path == "/v1/embeddings"
    assert "X-Internal-Token" not in req.headers
    data = json.loads(req.content)
    assert data["input"] == ["喝什么", "写 Java", "喜欢咖啡"]
    return httpx.Response(
        200,
        json={
            "data": [
                {"index": i, "embedding": v}
                for i, v in [(2, [1.0, 0.0]), (1, [0.0, 1.0]), (0, [1.0, 0.0])]
            ]
        },
    )


@pytest.mark.parametrize("live", [False, True])
async def test_rank_with_isolated_qdrant_or_recent_fallback(live):
    if live and not os.getenv("MEMORY_TEST_QDRANT_PORT"):
        pytest.skip("requires isolated loopback Qdrant")
    url = "http://127.0.0.1:" + (os.environ["MEMORY_TEST_QDRANT_PORT"] if live else "1")
    config = settings(
        memory_qdrant_url=url, memory_embedding_model="test", memory_profile_url="http://java"
    )
    gen = Generator("")
    async with httpx.AsyncClient(transport=httpx.MockTransport(embedding)) as embed:
        ranker = MemoryRanker(config, embeddings=embed)
        try:
            service = ChatMemoryService(Store(), gen, Profiles(), 5, ranker=ranker)
            await service.chat(ChatRequest(chatId="d", message="喝什么"), context())
            assert gen.calls[0]["profile"] == ["固定", "喜欢咖啡" if live else "写 Java"]
        finally:
            await ranker.close()
    if live:
        async with httpx.AsyncClient() as client:
            data = await client.post(
                url + "/collections/agent_memory_v1/points/count", json={"exact": True}
            )
            assert data.json()["result"]["count"] == 0


def test_dag_workers_share_snapshot_and_only_synthesis_is_saved():
    from test_dag_optimization import Synthesis, request

    class Runner(FakeRunner):
        def __init__(self):
            self.inputs = []

        async def run(self, goal, context):
            self.inputs.append(context.chat_memory)
            return await super().run(goal, context)

    config = redis_settings()
    config.memory_profile_url = ""
    config.agent_dag_optimization_enabled = True
    runner = Runner()
    with TestClient(create_app(config, runner, text_generator=Synthesis())) as client:
        client.post(
            "/agent/chat", headers=headers(), json={"chatId": "demo", "message": "previous"}
        ).raise_for_status()
        response = client.post(
            "/agent/dag/run?chatId=demo",
            headers=headers(),
            json=request().model_dump(by_alias=True),
        )
        assert response.status_code == 200
        assert (
            len(runner.inputs) == 2
            and runner.inputs[0] == runner.inputs[1]
            and "previous" in runner.inputs[0]
        )
        client.post(
            "/agent/run?chatId=demo", headers=headers(), json={"goal": "check"}
        ).raise_for_status()
        assert json.loads(runner.inputs[-1])["history"]["turns"] == [
            ["previous", "grounded synthesis"],
            ["investigate", "grounded synthesis"],
        ]
        client.delete("/agent/chat/demo", headers=headers()).raise_for_status()


async def test_clearing_during_ranking_blocks_stale_read_and_write():
    class Changed(Profiles):
        cleared = False

        async def recall(self, context):
            data = await super().recall(context)
            if self.cleared:
                data.generation += 1
                data.facts = []
            return data

    class Ranker:
        async def rank(self, query, facts, context):
            profiles.cleared = True
            return facts

    profiles = Changed()
    gen = Generator('{"fact":"喜欢茶"}')
    service = ChatMemoryService(Store(), gen, profiles, 5, ranker=Ranker(), auto_extract=True)
    await service.chat(ChatRequest(chatId="sample", message="喜欢茶"), context())
    assert len(gen.calls) == 1 and not gen.calls[0]["profile"] and not profiles.writes


async def test_budget_denial_never_contacts_embedding_service(monkeypatch):
    from agentscope_platform.infrastructure.agentscope import memory_ranker
    from test_budget_model import StubAuthority

    authority = StubAuthority(denied=True)
    monkeypatch.setattr(memory_ranker, "BudgetAuthorityClient", lambda _: authority)

    def forbidden(req):
        pytest.fail("must reserve before embedding")

    config = settings(
        memory_qdrant_url="http://127.0.0.1:1",
        memory_embedding_model="test",
        memory_profile_url="http://java",
    )
    config.token_budget_enabled = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as embed:
        ranker = MemoryRanker(config, embeddings=embed)
        try:
            assert await ranker.rank("query", ["one", "two"], context()) == ["one", "two"]
        finally:
            await ranker.close()


def test_memory_defaults_and_explicit_rollback():
    redis = dict(agent_session_store="redis", agent_session_redis_url="redis://localhost:6379")
    config = settings(**redis, memory_profile_url="http://java")
    assert config.memory_chat_enabled and config.memory_auto_extract_enabled
    assert config.memory_embedding_model == "memory-embedding"
    assert config.memory_qdrant_url == "http://localhost:6333"
    short = settings(**redis, memory_profile_url="")
    assert short.memory_chat_enabled and not short.memory_auto_extract_enabled
    assert not short.memory_qdrant_url
    off = settings(
        **redis,
        memory_profile_url="http://java",
        memory_auto_extract_enabled=False,
        memory_qdrant_url="",
    )
    assert not off.memory_auto_extract_enabled and not off.memory_qdrant_url
    assert not settings(**redis, memory_chat_enabled=False).memory_chat_enabled


@pytest.mark.parametrize("enabled,facts", [(True, ["喜欢茶"]), (True, []), (False, ["旧内容"])])
async def test_memory_inventory_uses_current_authorized_snapshot_only(enabled, facts):
    class Current(Profiles):
        async def recall(self, context):
            return Profile(
                tenantId="acme", userId="alice", enabled=enabled, generation=5, facts=facts
            )

    gen = Generator("unexpected")
    store = Store()
    service = ChatMemoryService(store, gen, Current(), 5, auto_extract=True)
    answer = await service.chat(
        ChatRequest(chatId="web", message="现在有什么记忆吗\uff1f"), context()
    )
    assert ("喜欢茶" if enabled and facts else "暂无" if enabled else "已停用") in answer.reply
    assert "旧内容" not in answer.reply and answer.preference_status == "none"
    assert not gen.calls and not hasattr(store, "history")
