"""V2 持久索引契约。真实 Qdrant 用隔离回环端口, 模型使用确定性替身。"""

import json
import os
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from agentscope_platform.api.app import create_app
from agentscope_platform.application.chat_memory import ChatMemoryService, ChatRequest, Profile
from agentscope_platform.domain.agent import TenantIdentity
from agentscope_platform.infrastructure.agentscope.memory_ranker import MemoryRanker
from test_api import FakeRunner, settings
from test_chat_memory import headers
from test_memory_extensions import Generator, Profiles, Store
from test_runner import context


def test_sync_requires_dedicated_signed_scope_and_enabled_writer():
    with TestClient(create_app(settings(), FakeRunner())) as client:
        payload = {"recordIds": [], "facts": []}
        url = "/internal/memory-index"
        assert client.post(url, headers=headers(), json=payload).status_code == 403
        auth = headers(scopes=("memory:index",))
        assert client.post(url, headers=auth, json=payload).status_code == 503
        payload["recordIds"] = [1]
        assert client.post(url, headers=auth, json=payload).status_code == 422


async def test_persistent_owner_isolation_replay_update_forget_and_old_fact():
    port = os.getenv("MEMORY_TEST_QDRANT_PORT")
    if not port:
        pytest.skip("requires isolated loopback Qdrant")
    config = settings(
        memory_qdrant_url="http://127.0.0.1:" + port,
        memory_profile_url="http://java",
        memory_embedding_model="test",
        memory_index_read=True,
        agent_session_store="redis",
        agent_session_redis_url="redis://127.0.0.1:6379",
    )
    calls = []

    def embed(request):
        inputs = json.loads(request.content)["input"]
        calls.extend(inputs)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": i, "embedding": [1, 0] if x in ("喝什么", "咖啡") else [0, 1]}
                    for i, x in enumerate(inputs)
                ]
            },
        )

    owner = replace(context(), identity=TenantIdentity(uuid4().hex, "alice"))
    other = replace(owner, identity=TenantIdentity(uuid4().hex, "alice"))
    ids = list(range(1, 52))
    facts = [f"事实{i}" for i in range(50)] + ["咖啡"]

    class FullPool(Profiles):
        async def recall(self, ctx):
            return Profile(
                tenantId=ctx.identity.tenant_id,
                userId="alice",
                enabled=True,
                generation=0,
                facts=facts,
                recordIds=ids,
                recallLimit=1,
            )

    async with httpx.AsyncClient(transport=httpx.MockTransport(embed)) as client:
        ranker = MemoryRanker(config, embeddings=client)
        try:
            for _ in range(12):
                if await ranker.sync(ids, facts, owner):
                    break
            assert await ranker.sync(ids, facts, owner)
            assert calls == facts
            await ranker.close()
            ranker = MemoryRanker(config, embeddings=client)
            gen = Generator("")
            service = ChatMemoryService(Store(), gen, FullPool(), 5, ranker=ranker)
            for ctx, expected in [(owner, "咖啡"), (other, "事实0")]:
                await service.chat(ChatRequest(chatId="sample", message="喝什么"), ctx)
                assert gen.calls[-1]["profile"] == [expected]
            assert calls[51:] == ["喝什么", "喝什么"]
            facts[-1] = "茶"
            assert await ranker.sync(ids, facts, owner)
            assert calls[53:] == ["茶"]
            assert await ranker.sync([], [], owner)
            assert await ranker.sync([1], ["已清除后新写入"], owner)
            assert await ranker.sync([], [], owner)
        finally:
            await ranker.close()


async def test_index_unavailable_falls_back_and_keeps_sync_pending():
    from agentscope_platform.application.chat_memory import MemoryUnavailable

    config = settings(
        memory_qdrant_url="http://127.0.0.1:1",
        memory_profile_url="http://java",
        memory_index_read=True,
        agent_session_store="redis",
        agent_session_redis_url="redis://127.0.0.1:6379",
    )

    def embed(request):
        assert json.loads(request.content)["input"] == ["问题"]
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(embed)) as client:
        ranker = MemoryRanker(config, embeddings=client)
        try:
            facts = ["新", "旧"]
            assert await ranker.rank("问题", facts, context(), [2, 1]) == facts
            with pytest.raises(MemoryUnavailable):
                await ranker.sync([2, 1], facts, context())
        finally:
            await ranker.close()
