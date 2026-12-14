"""本地旧模式/优化模式对照不替代运行中 Java/Python 的真实双跑。"""

import os
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from agentscope_platform.api.app import create_app
from agentscope_platform.evaluation.dag_shadow import evaluate_dag_shadow, load_dag_cases
from agentscope_platform.evaluation.shadow import Target
from test_api import FakeRunner, internal_token, settings
from test_dag_optimization import Synthesis


@pytest.mark.parametrize("shared", [False, True])
async def test_actual_http_modes_pass_same_readonly_shadow_contract(shared):
    url = ""
    if shared:
        password = os.getenv("DAG_REDIS_TEST_PASSWORD")
        if not password:
            pytest.skip("requires local Redis")
        url = (
            "redis://:"
            + quote(password, safe="")
            + "@127.0.0.1:"
            + str(int(os.getenv("DAG_REDIS_TEST_PORT", "46379")))
        )
    cases = load_dag_cases(Path("eval/baseline/dag-optimization-cases.jsonl"))
    legacy = create_app(settings(), FakeRunner())
    optimized = create_app(
        settings(
            agent_dag_optimization_enabled=True,
            agent_dag_capacity_redis_url=SecretStr(url),
            agent_dag_capacity_namespace=uuid4().hex,
        ),
        FakeRunner(),
        text_generator=Synthesis(),
    )
    async with (
        optimized.router.lifespan_context(optimized),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=legacy), base_url="http://legacy.localhost"
        ) as old_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=optimized), base_url="http://candidate.localhost"
        ) as new_client,
    ):

        async def route(request):
            client = old_client if request.url.host == "legacy.localhost" else new_client
            return await client.post(
                request.url.path, content=request.content, headers=request.headers
            )

        report = await evaluate_dag_shadow(
            cases,
            Target("legacy", "http://legacy.localhost", auth_token=internal_token()),
            Target("candidate", "http://candidate.localhost", auth_token=internal_token()),
            transport=httpx.MockTransport(route),
            suite_name="dag-optimization-offline",
        )
    assert report.passed
    assert len(report.samples) == 6
