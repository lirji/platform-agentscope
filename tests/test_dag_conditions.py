"""显式条件依赖结构化工具状态, 模型原文不能放行。"""

from dataclasses import replace

import pytest

from agentscope_platform.application.dag import AgentDagApplicationService, DagValidationError
from agentscope_platform.domain.agent import AgentExecution, AgentStep, ToolOutcome
from test_dag_optimization import Synthesis, request
from test_dag_service import RecordingRunner, context


def branches():
    return request(
        [
            {"id": "source", "description": "query"},
            {
                "id": "hit",
                "description": "found",
                "dependsOn": ["source"],
                "whenOutcome": "SUCCESS",
            },
            {
                "id": "miss",
                "description": "absent",
                "dependsOn": ["source"],
                "whenOutcome": "NO_DATA",
            },
        ]
    )


@pytest.mark.parametrize("outcome", [ToolOutcome.SUCCESS, ToolOutcome.NO_DATA, None])
async def test_branch_only_uses_current_tenant_tool_evidence(outcome):
    class Runner(RecordingRunner):
        async def run(self, goal, run_context):
            self.calls.append((goal, run_context))
            step = AgentStep(n=1, action="order_query", businessOutcome=outcome)
            return AgentExecution("SUCCESS NO_DATA", steps=(step,))

    runner = Runner()
    service = AgentDagApplicationService(runner, optimized=True, synthesizer=Synthesis())
    for tenant in ("one", "two"):
        runner.calls.clear()
        ctx = replace(context(), identity=replace(context().identity, tenant_id=tenant))
        reply = await service.run(branches(), ctx)
        expected = ["SKIPPED", "SKIPPED"]
        if outcome:
            expected = (
                ["DONE", "BYPASSED"] if outcome == ToolOutcome.SUCCESS else ["BYPASSED", "DONE"]
            )
        assert [r.result.stop_reason for r in reply.task_results] == ["DONE", *expected]
        assert reply.accepted_by_threshold is bool(outcome)
        assert len(runner.calls) == (2 if outcome else 1)
        assert all(ctx.identity.tenant_id == tenant for _, ctx in runner.calls)


async def test_missing_condition_source_refused_before_execution():
    runner = RecordingRunner()
    service = AgentDagApplicationService(runner, optimized=True, synthesizer=Synthesis())
    with pytest.raises(DagValidationError):
        await service.run(
            request([{"id": "x", "description": "a", "whenOutcome": "SUCCESS"}]), context()
        )
    assert not runner.calls
