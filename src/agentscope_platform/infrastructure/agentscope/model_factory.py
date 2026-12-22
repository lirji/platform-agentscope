from decimal import Decimal

from agentscope.credential import OpenAICredential
from agentscope.model import OpenAIChatModel
from pydantic import SecretStr

from agentscope_platform.core.config import Settings
from agentscope_platform.infrastructure.agentscope.closing_model import ClosingOpenAIChatModel


def build_openai_chat_model(
    settings: Settings,
    *,
    temperature: float,
    nexus_model: str | None = None,
    stream: bool,
    max_tokens: int | None = None,
    max_retries: int = 3,
    timeout_seconds: float | None = None,
    parallel_tool_calls: bool = True,
) -> OpenAIChatModel:
    if settings.nexus_bindings:
        max_retries = 0
        max_tokens = min(max_tokens or settings.nexus_max_output, settings.nexus_max_output)
        timeout_seconds = min(timeout_seconds or 30, 30)
    credential = OpenAICredential(
        api_key=SecretStr("dynamic-project-key")
        if settings.nexus_bindings
        else SecretStr(settings.gateway_api_key.get_secret_value()),
        base_url=settings.chat_base_url,
    )
    from agentscope_platform.infrastructure.agentscope.budget_model import BudgetedOpenAIChatModel

    if settings.token_budget_enabled and max_retries != 0:
        raise ValueError("shared model budget requires fail-once provider calls")
    if settings.token_budget_enabled and max_tokens is None:
        max_tokens = settings.token_budget_max_output_tokens
    model_type = (
        BudgetedOpenAIChatModel if settings.token_budget_enabled else ClosingOpenAIChatModel
    )
    client_options: dict[str, float | int] = {}
    if timeout_seconds is not None:
        client_options["timeout"] = timeout_seconds
    if settings.gateway_circuit_threshold:
        if max_retries:
            raise ValueError("gateway circuit requires fail-once model calls")
        client_options["timeout"] = min(
            timeout_seconds or settings.agent_timeout_seconds,
            settings.gateway_circuit_timeout_seconds,
        )
    if (
        settings.nexus_bindings
        or settings.token_budget_enabled
        or settings.agent_dag_optimization_enabled
        or settings.gateway_circuit_threshold
        or settings.memory_auto_extract_enabled
    ):
        # AgentScope 和 OpenAI 客户端各有重试机制。一次预留只允许一次供应商请求。
        client_options["max_retries"] = 0
    # 配置固定 GPT 时仍用阶段别名选择项目, 保持规划、评审和执行费用隔离。
    stage_alias = nexus_model or settings.gateway_model
    model = model_type(
        credential=credential,
        model=(settings.nexus_pinned_model or stage_alias)
        if settings.nexus_bindings
        else settings.gateway_model,
        parameters=OpenAIChatModel.Parameters(
            temperature=temperature,
            max_tokens=max_tokens,
            parallel_tool_calls=parallel_tool_calls,
        ),
        stream=stream,
        max_retries=max_retries,
        client_kwargs=client_options or None,
    )
    if settings.nexus_bindings:
        model.nexus_event_dir = settings.nexus_event_dir
        model.nexus = settings.nexus_projects
        model.nexus_alias = stage_alias
    if settings.gateway_circuit_threshold:
        model.circuit = settings.model_circuit
    if isinstance(model, BudgetedOpenAIChatModel):
        model.budget_settings = settings
    if settings.agent_dag_cost_rates_configured:
        model.diagnostic_input_rate = Decimal(str(settings.agent_input_cost_usd_per_million_tokens))
        model.diagnostic_output_rate = Decimal(
            str(settings.agent_output_cost_usd_per_million_tokens)
        )
    return model
