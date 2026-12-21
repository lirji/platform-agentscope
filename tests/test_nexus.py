"""项目绑定、跨租户隔离、只发一次与离线双跑。"""

import asyncio
import os

import httpx
import pytest
from agentscope.message import UserMsg

from agentscope_platform.core.config import Settings
from agentscope_platform.core.context import run_context
from agentscope_platform.domain.agent import RunContext, TenantIdentity
from agentscope_platform.infrastructure.agentscope.model_factory import build_openai_chat_model


def build(tmp_path, stream=False, url="http://127.0.0.1:19102/v1"):
    secret = tmp_path / "bindings"
    secret.write_text("demo\t1\ttest\ndemo2\t2\tother\n")
    settings = Settings(_env_file=None, nexus_base_url=url, nexus_bindings=str(secret))
    assert settings.agent_enabled
    return build_openai_chat_model(settings, temperature=0, stream=stream)


async def call(model, tenant):
    with run_context(RunContext(TenantIdentity(tenant, "user"), None, "test")):
        result = await model([UserMsg(name="user", content="hello")])
        if model.stream:
            async for chunk in result:
                if chunk.is_last:
                    return chunk
            raise AssertionError("missing end")
        return result


@pytest.mark.asyncio
async def test_concurrent_bindings(tmp_path):
    seen = []

    async def respond(req):
        seen.append(
            (
                req.headers["X-Expected-Project"],
                req.headers["Authorization"],
                req.headers["Idempotency-Key"],
            )
        )
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            json={
                "id": "demo",
                "model": "chat-default",
                "created": 0,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = build(tmp_path)
        model.client_kwargs["http_client"] = client
        await asyncio.gather(call(model, "demo"), call(model, "demo2"))
        assert {(p, k) for p, k, _ in seen} == {("1", "Bearer test"), ("2", "Bearer other")}
        assert len({i for _, _, i in seen}) == 2
        with pytest.raises(ValueError, match="binding"):
            await call(model, "DEMO")
        assert len(seen) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.skipif(not os.getenv("NEXUS_SANDBOX_PORT"), reason="requires isolated Go gateway")
async def test_live_sandbox(tmp_path, stream):
    port = int(os.environ["NEXUS_SANDBOX_PORT"])
    model = build(tmp_path, stream, f"http://127.0.0.1:{port}/v1")
    result = await call(model, "demo")
    assert "模拟引擎" in str(result)


def test_task_cost_and_role_limits(tmp_path):
    from agentscope_platform.core.nexus import NexusBindings

    s = Settings(
        _env_file=None,
        agent_dag_max_estimated_usd=0.5,
        agent_dag_cost_rates_configured=True,
        agent_input_cost_usd_per_million_tokens=1.0,
        agent_output_cost_usd_per_million_tokens=5.0,
    )
    assert s.effective_dag_token_limit == 100000
    with pytest.raises(ValueError, match="cost cap"):
        Settings(_env_file=None, agent_dag_max_estimated_usd=0.01)
    path = tmp_path / "roles"
    path.write_text("demo\t3\tdefault\ndemo\t4\tjudge\tchat-judge\n")
    routes = NexusBindings(str(path))
    with run_context(RunContext(TenantIdentity("demo", "u"), None, "t")):
        assert routes.resolve("chat-judge")[1]["X-Expected-Project"] == "4"
        assert routes.resolve("chat-default")[1]["X-Expected-Project"] == "3"


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("NEXUS_SANDBOX_PORT"), reason="requires isolated Go gateway")
async def test_tool_sandbox(tmp_path):
    port = int(os.environ["NEXUS_SANDBOX_PORT"])
    model = build(tmp_path, False, f"http://127.0.0.1:{port}/v1")
    with run_context(RunContext(TenantIdentity("demo", "user"), None, "trace")):
        result = await model(
            [UserMsg(name="user", content="!tool")],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "order_query",
                        "description": "test",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        )
    assert "order_query" in str(result)


def test_nexus_resume_keeps_rotation_but_detects_rebinding(tmp_path):
    from agentscope_platform.application.async_task import runtime_config_digest

    path = tmp_path / "roles"

    def digest(project, key):
        path.write_text(f"demo\t{project}\t{key}\n")
        return runtime_config_digest(
            Settings(
                _env_file=None, nexus_bindings=str(path), nexus_base_url="http://127.0.0.1:19102/v1"
            )
        )

    assert digest(1, "first") == digest(1, "second") != digest(2, "second")


def test_project_snapshot_tracks_model_and_digest_together(tmp_path):
    path = tmp_path / "bindings"
    path.write_text("demo\t1\tfirst\n")
    settings = Settings(
        _env_file=None, nexus_bindings=str(path), nexus_base_url="http://127.0.0.1:19102/v1"
    )
    assert settings.nexus_routes == [("demo", "1", "*")]
    path.write_text("demo\t2\tsecond\n")
    with run_context(RunContext(TenantIdentity("demo", "u"), None, "t")):
        assert settings.nexus_projects.resolve("chat-default")[1]["X-Expected-Project"] == "1"


@pytest.mark.asyncio
async def test_pinned_gpt_preserves_project_scope(tmp_path):
    import json

    from agentscope_platform.application.async_task import runtime_config_digest

    file = tmp_path / "stages"
    aliases = ("chat-default", "chat-reasoning", "chat-judge")
    file.write_text("".join(f"demo\t{i}\tkey-{i}\t{alias}\n" for i, alias in enumerate(aliases, 1)))
    settings = Settings(
        _env_file=None,
        nexus_bindings=str(file),
        nexus_base_url="http://127.0.0.1:19120/v1",
        nexus_pinned_model="gpt-4.1",
    )
    with pytest.raises(ValueError, match="requires project bindings"):
        Settings(_env_file=None, nexus_pinned_model="gpt-4.1")
    assert runtime_config_digest(settings) != runtime_config_digest(
        settings.model_copy(update={"nexus_pinned_model": "gpt-4.1-mini"})
    )
    sent = []

    async def respond(request):
        model = json.loads(request.content)["model"]
        sent.append(
            (model, request.headers["X-Expected-Project"], request.headers["Authorization"])
        )
        return httpx.Response(
            200,
            json={
                "id": "response",
                "model": model,
                "created": 0,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        for alias in (None, *aliases[1:]):
            model = build_openai_chat_model(
                settings, temperature=0, stream=False, nexus_model=alias
            )
            model.client_kwargs["http_client"] = client
            await call(model, "demo")
    assert sent == [("gpt-4.1", str(i), f"Bearer key-{i}") for i in range(1, 4)]
