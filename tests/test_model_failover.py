"""通过真实 SDK 与离线 HTTP 传输验证跨调用切换和熔断恢复。"""

import asyncio
import json
from unittest.mock import Mock

import httpx
import openai
import pytest
from agentscope.message import UserMsg
from pydantic import SecretStr, ValidationError

from agentscope_platform.application.async_task import runtime_config_digest
from agentscope_platform.core.config import Settings
from agentscope_platform.infrastructure.agentscope.model_factory import build_openai_chat_model


def configured(**overrides):
    options = dict(
        gateway_api_key=SecretStr("offline"),
        gateway_circuit_threshold=1,
        gateway_standby_model="backup",
    )
    return Settings(_env_file=None, **(options | overrides))


def build(config, client, stream=False):
    model = build_openai_chat_model(config, temperature=0, stream=stream, max_retries=0)
    model.client_kwargs["http_client"] = client
    return model


def ok():
    return httpx.Response(
        200,
        json={
            "id": "offline",
            "model": "demo",
            "created": 0,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "ok"},
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        },
    )


def prompt():
    return [UserMsg(name="u", content="hello")]


def test_config_and_digest():
    assert runtime_config_digest(Settings(_env_file=None)) == (
        "sha256:93750ee29491f88d8d55e34b585fd6c31f1f962762bd3491e94f8d7056ec8a81"
    )
    for options in (
        {"gateway_circuit_threshold": 0},
        {"gateway_standby_model": "chat-default"},
        {"agent_model_max_retries": 1},
        {"gateway_standby_model": "https://bad.example"},
    ):
        with pytest.raises(ValidationError):
            configured(**options)
    assert runtime_config_digest(configured()) != runtime_config_digest(
        configured(gateway_standby_model="other")
    )


async def test_sdk_switches_next_call_only_and_opens_both():
    seen = []

    def send(req):
        seen.append(json.loads(req.content)["model"])
        return httpx.Response(503)

    config = configured()
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        for _ in range(2):
            with pytest.raises(openai.InternalServerError):
                await build(config, client)(prompt())
        with pytest.raises(RuntimeError, match="unavailable"):
            await build(config, client)(prompt())
    assert seen == ["chat-default", "backup"]


@pytest.mark.parametrize("code", [400, 401, 429, 503])
async def test_legacy_and_candidate_offline_comparison(code):
    for enabled in (False, True):
        seen = []

        def send(req, seen=seen):
            seen.append(json.loads(req.content)["model"])
            return httpx.Response(code) if len(seen) == 1 else ok()

        config = (
            configured()
            if enabled
            else configured(
                gateway_circuit_threshold=0,
                gateway_standby_model="",
                agent_dag_optimization_enabled=True,
            )
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            model = build(config, client)
            with pytest.raises(openai.APIStatusError):
                await model(prompt())
            assert (await model(prompt())).is_last
            assert model.model == "chat-default"
        assert seen == ["chat-default", "backup" if enabled and code == 503 else "chat-default"]


async def test_one_probe_under_load_and_no_late_success_reset(monkeypatch):
    from agentscope_platform.core import model_circuit

    clock = Mock(return_value=10.0)
    monkeypatch.setattr(model_circuit, "monotonic", clock)
    config = configured(gateway_circuit_recovery_seconds=5)
    seen = []
    slow, probe = asyncio.Event(), asyncio.Event()
    started, checking = asyncio.Event(), asyncio.Event()

    async def send(req):
        seen.append(json.loads(req.content)["model"])
        if len(seen) == 1:
            started.set()
            await slow.wait()
        elif len(seen) == 2:
            raise httpx.ConnectError("offline")
        elif len(seen) == 4:
            checking.set()
            await probe.wait()
        return ok()

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        model = build(config, client)
        old = asyncio.create_task(model(prompt()))
        await asyncio.wait_for(started.wait(), 3)
        with pytest.raises(openai.APIConnectionError):
            await model(prompt())
        slow.set()
        await old
        await model(prompt())
        assert seen[-1] == "backup"
        clock.return_value = 16.0
        check = asyncio.create_task(model(prompt()))
        await asyncio.wait_for(checking.wait(), 3)
        clock.return_value = 25.0
        await asyncio.gather(*(model(prompt()) for _ in range(64)))
        assert seen[3:] == ["chat-default"] + ["backup"] * 64
        probe.set()
        await check
        await model(prompt())
        assert seen[-1] == "chat-default"


async def test_partial_stream_fails_once_and_next_request_uses_standby():
    from agentscope_platform.api.conversation_app import create_conversation_app
    from agentscope_platform.infrastructure.agentscope.conversation_candidate import (
        ConversationCandidate,
    )
    from test_conversation_candidate import BODY, SECRET, parse, token

    seen = []
    closed = []

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (
                b'data: {"id":"a","model":"primary","created":1,"object":"chat.completion.chunk",'
                b'"choices":[{"index":0,"delta":{"role":"assistant","content":"hi"}}]}\n\n'
            )
            raise httpx.ReadError("private transport failure")

        async def aclose(self):
            closed.append(True)

    def send(req):
        seen.append(json.loads(req.content)["model"])
        return httpx.Response(200, stream=Broken(), headers={"content-type": "text/event-stream"})

    config = configured(internal_jwt_secret=SecretStr(SECRET))
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        candidate = ConversationCandidate(config, model=build(config, client, True))
        app = create_conversation_app(config, candidate)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://candidate"
        ) as api:
            for _ in range(3):
                reply = await api.post(
                    "/internal/conversation/stream",
                    json=BODY,
                    headers={"X-Internal-Token": token()},
                )
                events = parse(reply)
                assert [e["type"] for e in events] == (["token", "error"] if _ < 2 else ["error"])
                assert events[-1]["data"] == "CONVERSATION_STREAM_FAILED"
                assert "private" not in reply.text
    assert seen == ["chat-default", "backup"]
    assert len(closed) == 2


async def test_budget_rejection_does_not_open_or_charge_other_tenant(monkeypatch):
    from agentscope_platform.core.context import run_context
    from agentscope_platform.domain.agent import RunContext, TenantIdentity
    from agentscope_platform.infrastructure.agentscope import budget_model
    from test_budget_model import StubAuthority

    authority = StubAuthority(denied=True)
    monkeypatch.setattr(budget_model, "BudgetAuthorityClient", lambda _: authority)
    config = configured(
        token_budget_enabled=True,
        token_budget_service_secret=SecretStr("dedicated-offline-budget-service-test-123"),
    )
    seen = []

    def send(req):
        seen.append(json.loads(req.content)["model"])
        return httpx.Response(503) if len(seen) == 1 else ok()

    first = RunContext(TenantIdentity("one", "user"), None, "t1")
    second = RunContext(TenantIdentity("two", "user"), None, "t2")
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        model = build(config, client)
        with run_context(first), pytest.raises(budget_model.ModelBudgetError):
            await model(prompt())
        authority.denied = False
        with run_context(first), pytest.raises(openai.InternalServerError):
            await model(prompt())
        with run_context(second):
            await model(prompt())
    assert seen == ["chat-default", "backup"]
    assert [ctx for ctx, _ in authority.held] == [first, second]
    assert authority.settled == [(second, 3)]


async def test_half_open_cancelled_probe_and_failed_recovery(monkeypatch):
    from agentscope_platform.core import model_circuit

    clock = Mock(return_value=10.0)
    monkeypatch.setattr(model_circuit, "monotonic", clock)
    config = configured(
        gateway_standby_model="", gateway_circuit_recovery_seconds=5, gateway_circuit_threshold=2
    )
    circuit = config.model_circuit
    for outcome, expected in [
        (False, "failure"),
        (True, "success"),
        (False, "failure"),
        (False, "opened"),
    ]:
        assert circuit.finish(circuit.select(), outcome) == expected
    assert circuit.select() is None
    clock.return_value = 15.0
    entered = asyncio.Event()

    async def send(req):
        entered.set()
        await asyncio.Event().wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        pending = asyncio.create_task(build(config, client)(prompt()))
        await asyncio.wait_for(entered.wait(), 3)
        assert circuit.select() is None
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    check = circuit.select()
    assert check.probe
    assert circuit.finish(check, False) == "opened"
    assert circuit.select() is None
    clock.return_value = 20.0
    assert circuit.finish(circuit.select(), True) == "recovered"
    assert not circuit.select().probe


async def test_no_reservation_when_open_and_independent_service_is_healthy(monkeypatch):
    from agentscope_platform.core.context import run_context
    from agentscope_platform.infrastructure.agentscope import budget_model
    from test_budget_model import StubAuthority, context

    authority = StubAuthority()
    monkeypatch.setattr(budget_model, "BudgetAuthorityClient", lambda _: authority)
    config = configured(
        token_budget_enabled=True,
        gateway_standby_model="",
        token_budget_service_secret=SecretStr("dedicated-offline-budget-service-test-123"),
    )
    requests = []

    def send(req):
        requests.append(req)
        if len(requests) == 1:
            raise httpx.ReadTimeout("slow")
        return ok()

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        with run_context(context()):
            with pytest.raises(openai.APITimeoutError):
                await build(config, client)(prompt())
            with pytest.raises(RuntimeError, match="unavailable"):
                await build(config, client)(prompt())
            await build(configured(), client)(prompt())
    assert len(authority.held) == 1
    assert len(requests) == 2
