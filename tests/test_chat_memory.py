"""离线模型和真实 Redis 分别验证对话契约与跨副本隔离。"""

import asyncio
import json
import os
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from agentscope_platform.api.app import create_app
from agentscope_platform.application.chat_memory import History, MemoryConflict
from agentscope_platform.infrastructure.http.platform_client import PlatformClient
from agentscope_platform.infrastructure.persistence.chat_memory import RedisChatHistory
from internal_jwt_support import signed_internal_token
from test_api import TEST_SECRET, settings


def headers(user="alice", tenant="acme", scopes=("agent", "chat")):
    return {
        "X-Internal-Token": signed_internal_token(
            TEST_SECRET, tenant=tenant, user=user, scopes=scopes
        )
    }


class Generator:
    def __init__(self):
        self.calls = []

    async def generate(self, system_prompt, user_prompt, context, **kwargs):
        self.calls.append(json.loads(user_prompt))
        return "answer"


def test_auth_and_disabled():
    with TestClient(create_app(settings())) as api:
        body = {"chatId": "demo", "message": "hello"}
        assert api.post("/agent/chat", json=body).status_code == 401
        assert (
            api.post("/agent/chat", headers=headers(scopes=("agent",)), json=body).status_code
            == 403
        )
        assert api.post("/agent/chat", headers=headers(), json=body).status_code == 503
        assert (
            api.post("/agent/chat", headers=headers(), json={**body, "userId": "eve"}).status_code
            == 422
        )


def test_summary_is_bounded_and_preserves_latest_turn():
    state = History()
    for i in range(30):
        state = state.append(str(i) + "问题" * 400, "答案" * 500)
    assert state.excerpts and len(state.turns) < 30
    assert state.turns[-1][0].startswith("29")
    assert len(state.model_dump_json().encode()) <= 12288


def redis_settings():
    if not os.getenv("DAG_REDIS_TEST_PASSWORD"):
        pytest.skip("requires local Redis")
    url = (
        "redis://:"
        + quote(os.environ["DAG_REDIS_TEST_PASSWORD"], safe="")
        + "@127.0.0.1:"
        + str(int(os.getenv("DAG_REDIS_TEST_PORT", "46379")))
    )
    return settings(
        memory_chat_enabled=True,
        memory_profile_url="http://java",
        memory_auto_extract_enabled=False,
        memory_qdrant_url="",
        agent_session_store="redis",
        agent_session_redis_url=SecretStr(url),
        agent_session_redis_namespace=uuid4().hex,
    )


def test_real_redis_multiturn_and_governed_profile(monkeypatch):
    config = redis_settings()
    approved = []
    writes = []

    def send(request):
        assert request.headers["X-Internal-Token"]
        assert request.url.path == "/internal/agent-memory"
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "tenantId": "acme",
                    "userId": "alice",
                    "facts": approved,
                    "generation": 7,
                    "enabled": True,
                },
            )
        writes.append(json.loads(request.content))
        return httpx.Response(200, json={"pending": True})

    import agentscope_platform.api.app as module

    monkeypatch.setattr(
        module,
        "PlatformClient",
        lambda cfg, guards: PlatformClient(cfg, transport=httpx.MockTransport(send), guards=guards),
    )
    generator = Generator()

    def ask(api, chat, message, **extra):
        return api.post(
            "/agent/chat", headers=headers(), json={"chatId": chat, "message": message, **extra}
        )

    with TestClient(create_app(config, text_generator=generator)) as api:
        assert ask(api, "a", "hello", preference="喜欢茶").json()["preferenceStatus"] == "pending"
        assert writes == [{"text": "喜欢茶", "generation": 7, "chatId": "a"}]
    with TestClient(create_app(config, text_generator=generator)) as api:
        assert ask(api, "a", "continue").status_code == 200
        assert generator.calls[-1]["history"]["turns"] == [["hello", "answer"]]
        assert not generator.calls[-1]["profile"]
        approved.append("喜欢茶")
        assert ask(api, "b", "new").status_code == 200
        assert generator.calls[-1]["profile"] == approved
        assert not generator.calls[-1]["history"]["turns"]
        approved.clear()
        assert api.delete("/agent/chat/a", headers=headers()).status_code == 204
        assert ask(api, "a", "restart").status_code == 200
        assert not generator.calls[-1]["history"]["turns"]
        assert not generator.calls[-1]["profile"]
        for chat in ("a", "b"):
            assert api.delete("/agent/chat/" + chat, headers=headers()).status_code == 204


async def test_two_replicas_and_delete_during_generation():
    config = redis_settings()
    one, two = RedisChatHistory(config), RedisChatHistory(config)
    try:
        async with one.turn("same") as first:
            with pytest.raises(MemoryConflict):
                async with two.turn("same"):
                    pytest.fail()
            await two.clear("same")
            async with two.turn("same") as second:
                with pytest.raises(MemoryConflict):
                    await first.save(History())
                await second.save(History().append("fresh", "reply"))
        async with one.turn("same") as latest:
            assert latest.history.turns == [("fresh", "reply")]
        await one.clear("same")
    finally:
        await asyncio.gather(one.close(), two.close())


def test_legacy_run_is_stateless_and_opt_in_agent_shares_chat_without_writes():
    from test_api import FakeRunner

    config = redis_settings()
    config.memory_profile_url = ""
    generator = Generator()
    runner = FakeRunner()
    with TestClient(create_app(config, runner, text_generator=generator)) as api:
        old = api.post("/agent/run", headers=headers(), json={"goal": "legacy"})
        assert old.status_code == 200 and runner.context.chat_memory is None
        url = "/agent/run?chatId=demo"
        assert (
            api.post(
                "/agent/chat", headers=headers(), json={"chatId": "demo", "message": "hello"}
            ).status_code
            == 200
        )
        current = api.post(url, headers=headers(), json={"goal": "what next"})
        assert current.json()["goal"] == "what next"
        assert "hello" in runner.context.chat_memory and "legacy" not in runner.context.chat_memory
        assert "refund_start" not in runner.context.allowed_tools
        for who in [
            headers(user="bob"),
            headers(tenant="other"),
            headers(scopes=("agent", "chat", "extra")),
        ]:
            assert api.post(url, headers=who, json={"goal": "unrelated"}).status_code == 200
            assert "hello" not in runner.context.chat_memory
            assert api.delete("/agent/chat/demo", headers=who).status_code == 204


async def test_real_agent_model_receives_history_without_mutating_current_goal(monkeypatch):
    from dataclasses import replace

    import openai

    from agentscope_platform.infrastructure.agentscope.runner import AgentScopeRunner
    from test_model_failover import ok
    from test_runner import context

    sent = []

    def send(request):
        sent.append(json.loads(request.content))
        return ok()

    config = settings()
    platform = PlatformClient(config)
    original = openai.AsyncClient
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        monkeypatch.setattr(openai, "AsyncClient", lambda **kw: original(http_client=client, **kw))
        runner = AgentScopeRunner(config, platform)
        result = await runner.run(
            "next question",
            replace(
                context(), chat_memory="past-question", allowed_tools=frozenset({"current_time"})
            ),
        )
    await platform.close()
    assert result.stop_reason == "DONE"
    assert len(sent) == 1
    assert any("past-question" in str(m) and m["role"] == "user" for m in sent[0]["messages"])
    contents = [str(m) for m in sent[0]["messages"] if m["role"] == "user"]
    assert next(i for i, m in enumerate(contents) if "past-question" in m) < next(
        i for i, m in enumerate(contents) if "next question" in m
    )
    assert [t["function"]["name"] for t in sent[0]["tools"]] == ["current_time"]


async def test_wrong_owner_and_uncertain_proposal_never_replay():
    from contextlib import asynccontextmanager

    from agentscope_platform.application.chat_memory import (
        ChatMemoryService,
        ChatRequest,
        MemoryUnavailable,
        Turn,
    )
    from test_runner import context

    saves = []

    class Store:
        @asynccontextmanager
        async def turn(self, key):
            async def save(history):
                saves.append(history)

            yield Turn(History(), save)

    posts = []

    def send(request):
        assert request.headers["X-Internal-Token"] == context().internal_token
        if request.method == "POST":
            posts.append(request)
            raise httpx.ReadTimeout("confidential")
        return httpx.Response(
            200,
            json={
                "tenantId": "acme",
                "userId": user,
                "generation": 1,
                "enabled": True,
                "facts": ["private"],
            },
        )

    client = PlatformClient(
        settings(memory_profile_url="http://java"), transport=httpx.MockTransport(send)
    )
    generator = Generator()
    service = ChatMemoryService(Store(), generator, client, 5)
    data = ChatRequest(chatId="demo", message="now", preference="tea")
    user = "someone-else"
    with pytest.raises(MemoryUnavailable):
        await service.chat(data, context())
    assert not saves and not generator.calls and not posts
    user = "alice"
    assert (await service.chat(data, context())).preference_status == "unknown"
    assert len(saves) == len(generator.calls) == len(posts) == 1
    assert "private" not in saves[0].model_dump_json()
    await client.close()


def test_redis_outage_does_not_generate_a_stateless_reply():
    config = settings(
        memory_chat_enabled=True,
        agent_session_store="redis",
        agent_session_redis_url=SecretStr("redis://127.0.0.1:1"),
    )
    generator = Generator()
    with TestClient(create_app(config, text_generator=generator)) as api:
        r = api.post("/agent/chat", headers=headers(), json={"chatId": "demo", "message": "test"})
        assert r.status_code == 503 and "127.0.0.1" not in r.text
        assert api.delete("/agent/chat/demo", headers=headers()).status_code == 503
        assert not generator.calls


def test_failed_turn_never_enters_memory_or_holds_lease():
    from agentscope_platform.application.ports import TextGenerationError

    class Flaky(Generator):
        async def generate(self, *args, **kwargs):
            result = await super().generate(*args, **kwargs)
            if len(self.calls) == 1:
                raise TextGenerationError("private provider message")
            return result

    config = redis_settings()
    config.memory_profile_url = ""
    generator = Flaky()
    with TestClient(create_app(config, text_generator=generator)) as api:
        body = {"chatId": "demo", "message": "should not persist"}
        result = api.post("/agent/chat", headers=headers(), json=body)
        assert result.status_code == 502 and "private" not in result.text
        body["message"] = "next"
        assert api.post("/agent/chat", headers=headers(), json=body).status_code == 200
        assert not generator.calls[-1]["history"]["turns"]
        assert api.delete("/agent/chat/demo", headers=headers()).status_code == 204
