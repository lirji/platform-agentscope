from decimal import Decimal
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import (
    Field,
    SecretStr,
    TypeAdapter,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from agentscope_platform.core.model_circuit import ModelCircuit
from agentscope_platform.core.nexus import NexusBindings
from agentscope_platform.domain.mcp import McpToolBinding
from agentscope_platform.domain.sibling import (
    ChainStepDefinition,
    VotingStrategy,
)

DEFAULT_CHAIN_STEPS_JSON = """
[
  {
    "name": "translate",
    "instruction": "把输入内容翻译成英文，只输出译文，不要额外解释",
    "gateMinLength": 10
  },
  {
    "name": "summarize",
    "instruction": "用一句中文概括上一步英文内容的要点",
    "gateMinLength": 8
  }
]
""".strip()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_env: str = "local"
    app_host: str = "0.0.0.0"
    app_port: int = 8085
    app_log_level: str = "INFO"

    gateway_base_url: str = "http://localhost:4000/v1"
    nexus_event_dir: str = ""
    nexus_base_url: str = ""
    nexus_bindings: str = ""
    nexus_pinned_model: Literal["", "gpt-4.1", "gpt-4.1-mini"] = ""
    nexus_max_output: int = Field(default=1024, ge=1, le=4096)
    gateway_api_key: SecretStr = SecretStr("")
    gateway_model: str = "chat-default"
    gateway_circuit_threshold: int = Field(default=0, ge=0, le=100)
    gateway_circuit_timeout_seconds: float = Field(default=20, gt=0, le=3600)
    gateway_circuit_recovery_seconds: float = Field(default=30, ge=1, le=3600)
    gateway_standby_model: str = Field(default="", pattern=r"^([A-Za-z0-9][A-Za-z0-9_.-]{0,127})?$")
    gateway_temperature: float = Field(default=0.2, ge=0, le=2)
    token_budget_enabled: bool = False
    token_budget_base_url: str = "http://conversation-service:8081"
    token_budget_service_secret: SecretStr = SecretStr("")
    token_budget_timeout_seconds: float = Field(default=2, gt=0, le=10)
    token_budget_max_input_bytes: int = Field(default=131_072, ge=1, le=524_288)
    token_budget_fallback_output_tokens: int = Field(default=0, ge=0, le=131_072)
    token_budget_max_output_tokens: int = Field(default=4_096, ge=1, le=131_072)
    token_budget_media_allowance: int = Field(default=16_384, ge=0, le=65_536)
    agent_max_steps: int = Field(default=8, ge=1, le=100)
    agent_max_tokens: int = Field(default=24_000, ge=0, le=1_000_000)
    agent_timeout_seconds: float = Field(default=120, ge=0, le=3_600)
    agent_model_max_output_tokens: int = Field(default=4_096, ge=0, le=131_072)
    # LiteLLM owns provider retry/failover. Retrying again in the orchestrator
    # multiplies latency and cost, so the application layer is fail-once by default.
    agent_model_max_retries: int = Field(default=0, ge=0, le=3)
    agent_max_repeats: int = Field(default=3, ge=2, le=20)
    agent_loop_window: int = Field(default=6, ge=2, le=100)
    agent_rag_top_k: int = Field(default=5, ge=1, le=20)
    agent_rag_min_score: float = Field(default=0, ge=0)
    agent_rag_category: str | None = None
    agent_v2_enabled: bool = False
    agent_dag_max_tasks: int = Field(default=6, ge=1, le=100)
    # inline 保留旧模式; 持久化角色在校验时默认启用优化, 显式配置优先。
    agent_dag_optimization_enabled: bool = False
    agent_dag_capacity_redis_url: SecretStr = SecretStr("")
    agent_dag_capacity_namespace: str = Field(default="default", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    agent_dag_tenant_max_workers: int = Field(default=2, ge=1, le=32)
    agent_dag_max_inflight_workers: int = Field(default=128, ge=1, le=1024)
    agent_dag_tenant_max_inflight_workers: int = Field(default=32, ge=1, le=1024)
    agent_dag_timeout_seconds: float = Field(default=300, gt=0, le=3600)
    agent_dag_result_reuse_ttl_seconds: float = Field(default=30, ge=0, le=300)
    agent_dag_max_model_calls: int = Field(default=64, ge=1, le=1000)
    agent_dag_max_estimated_usd: float = Field(default=0, ge=0, allow_inf_nan=False)
    agent_dag_max_reserved_tokens: int = Field(default=240_000, ge=1, le=10_000_000)
    agent_dag_max_evidence_chars: int = Field(default=48_000, ge=1000, le=60_000)
    agent_dag_max_parallel_workers: int = Field(default=8, ge=1, le=32)
    agent_dag_replan_enabled: bool = True
    agent_dag_replan_max_replans: int = Field(default=1, ge=0, le=5)
    agent_dag_replan_threshold: float = Field(default=0.75, ge=0, le=1)
    agent_dag_replan_weight_correctness: float = Field(default=0.5, ge=0)
    agent_dag_replan_weight_completeness: float = Field(default=0.35, ge=0)
    agent_dag_replan_weight_clarity: float = Field(default=0.15, ge=0)
    agent_planner_max_tokens: int = Field(default=1_200, ge=128, le=8_192)
    agent_planner_timeout_seconds: float = Field(default=30, gt=0, le=300)
    agent_planner_max_retries: int = Field(default=0, ge=0, le=3)
    agent_chaining_steps_json: str = DEFAULT_CHAIN_STEPS_JSON
    agent_voting_n: int = Field(default=3, ge=1, le=50)
    agent_voting_max_candidates: int = Field(default=10, ge=1, le=50)
    agent_voting_strategy: VotingStrategy = VotingStrategy.MAJORITY
    agent_voting_min_agreement: float = Field(default=0.5, ge=0, le=1)
    agent_sibling_max_parallel_workers: int = Field(default=10, ge=1, le=50)
    agent_reflexion_threshold: float = Field(default=0.75, ge=0, le=1)
    agent_reflexion_max_attempts: int = Field(default=2, ge=0, le=10)
    agent_reflexion_weight_correctness: float = Field(default=0.4, ge=0)
    agent_reflexion_weight_completeness: float = Field(default=0.4, ge=0)
    agent_reflexion_weight_clarity: float = Field(default=0.2, ge=0)
    memory_chat_enabled: bool = False
    memory_profile_url: str = ""
    memory_auto_extract_enabled: bool = False
    memory_scopes_enabled: bool = False
    memory_multi_extract_enabled: bool = False
    memory_index_write: bool = False
    memory_index_read: bool = False
    memory_index_ranking: Literal["semantic", "hybrid"] = "semantic"
    memory_embedding_model: str = "memory-embedding"
    memory_qdrant_url: str = ""
    memory_qdrant_api_key: SecretStr = SecretStr("")
    agent_session_store: Literal["memory", "redis"] = "memory"
    agent_session_redis_url: SecretStr = SecretStr("")
    agent_session_redis_namespace: str = Field(
        default="agentscope:agent-session",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,127}$",
    )
    agent_session_ttl_seconds: int = Field(default=86_400, ge=300, le=2_592_000)
    agent_session_lease_seconds: int = Field(default=180, ge=30, le=3_600)

    internal_auth_required: bool = True
    internal_jwt_header: str = "X-Internal-Token"
    internal_jwt_algorithm: str = "HS256"
    internal_jwt_secret: SecretStr = SecretStr("")
    internal_jwt_public_key: SecretStr = SecretStr("")
    internal_jwt_public_key_file: Path | None = None
    internal_jwt_issuer: str = Field(
        default="langchain4j-platform",
        pattern=r"^\S{1,128}$",
    )
    internal_jwt_audience: str = Field(
        default="platform-internal",
        pattern=r"^\S{1,128}$",
    )
    internal_jwt_key_id: str = Field(
        default="platform-internal-v1",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )
    internal_jwt_token_use: str = Field(
        default="internal_access",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
    )
    internal_jwt_clock_skew_seconds: int = Field(default=5, ge=0, le=30)
    internal_jwt_max_ttl_seconds: int = Field(default=300, ge=30, le=900)

    knowledge_base_url: str = "http://localhost:8084"
    analytics_base_url: str = "http://localhost:8083"
    analytics_external_planner_shadow_enabled: bool = False
    analytics_external_planner_max_tables: int = Field(default=20, ge=1, le=100)
    workflow_base_url: str = "http://localhost:8082"
    agent_refund_start_enabled: bool = False
    agent_refund_dispatch_enabled: bool = False
    refund_dispatch_secret: SecretStr = SecretStr("")
    agent_confirmation_header: str = Field(
        default="X-Agent-Confirmation-Grants",
        pattern=r"^[A-Za-z][A-Za-z0-9-]{0,63}$",
    )
    agent_confirmation_secret: SecretStr = SecretStr("")
    agent_confirmation_issuer: str = Field(
        default="agentscope-platform", min_length=1, max_length=128
    )
    agent_confirmation_audience: str = Field(
        default="agentscope-tool-execution",
        min_length=1,
        max_length=128,
    )
    agent_confirmation_key_id: str = Field(
        default="agentscope-confirmation-v1",
        min_length=1,
        max_length=128,
    )
    agent_confirmation_ttl_seconds: int = Field(default=120, ge=30, le=300)
    agent_confirmation_clock_skew_seconds: int = Field(default=5, ge=0, le=30)
    agent_confirmation_max_grants: int = Field(default=8, ge=1, le=16)
    agent_confirmation_replay_store: Literal["memory", "redis"] = "memory"
    agent_confirmation_redis_url: SecretStr = SecretStr("")
    agent_confirmation_redis_namespace: str = Field(
        default="agentscope:tool-confirmation",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,127}$",
    )
    agent_downstream_jwt_header: str = Field(
        default="X-Agent-Service-Token",
        pattern=r"^[A-Za-z][A-Za-z0-9-]{0,63}$",
    )
    agent_downstream_jwt_secret: SecretStr = SecretStr("")
    agent_downstream_jwt_issuer: str = Field(
        default="agentscope-platform",
        pattern=r"^\S{1,128}$",
    )
    agent_downstream_jwt_subject: str = Field(
        default="agentscope-orchestrator",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )
    agent_downstream_jwt_key_id: str = Field(
        default="agentscope-downstream-v1",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )
    agent_downstream_jwt_ttl_seconds: int = Field(default=60, ge=30, le=120)
    agent_mcp_audience: str = Field(default="mcp-provider", pattern=r"^\S{1,128}$")
    agent_browser_audience: str = Field(default="browser-sandbox", pattern=r"^\S{1,128}$")
    agent_code_audience: str = Field(default="code-sandbox", pattern=r"^\S{1,128}$")
    agent_mcp_enabled: bool = False
    agent_mcp_url: str = ""
    agent_mcp_tools_json: str = "[]"
    agent_mcp_max_arguments_bytes: int = Field(default=65_536, ge=1024, le=1_048_576)
    agent_mcp_max_result_chars: int = Field(default=32_768, ge=1024, le=262_144)
    agent_browser_enabled: bool = False
    agent_browser_sandbox_url: str = ""
    agent_browser_allowed_hosts_json: str = "[]"
    agent_browser_timeout_seconds: float = Field(default=15, gt=0, le=300)
    agent_browser_max_input_chars: int = Field(default=4000, ge=100, le=20_000)
    agent_browser_max_output_chars: int = Field(default=20_000, ge=1000, le=100_000)
    agent_code_exec_enabled: bool = False
    agent_code_sandbox_url: str = ""
    agent_code_timeout_seconds: float = Field(default=3, ge=0.1, le=300)
    agent_code_max_source_chars: int = Field(default=4000, ge=100, le=20_000)
    agent_code_max_output_chars: int = Field(default=2000, ge=100, le=100_000)
    agent_code_max_memory_mb: int = Field(default=64, ge=16, le=1024)
    agent_code_max_processes: int = Field(default=4, ge=1, le=64)
    order_base_url: str = "http://localhost:8093"
    http_connect_timeout_seconds: float = Field(default=1, gt=0)
    http_read_timeout_seconds: float = Field(default=10, gt=0)
    http_max_connections: int = Field(default=100, ge=1, le=1000)
    http_max_keepalive_connections: int = Field(default=20, ge=0, le=1000)
    http_keepalive_expiry_seconds: float = Field(default=30, gt=0, le=300)
    http_dependency_max_concurrent: int = Field(default=32, ge=1, le=1000)
    http_circuit_failure_threshold: int = Field(default=5, ge=1, le=100)
    http_circuit_recovery_seconds: float = Field(default=15, gt=0, le=300)
    readiness_probe_timeout_seconds: float = Field(default=2, gt=0, le=10)
    # Java管理端口可与业务端口分离; 留空兼容既有未拆端口的部署。
    async_task_management_base_url: str = ""
    knowledge_management_base_url: str = ""
    analytics_management_base_url: str = ""
    workflow_management_base_url: str = ""
    order_management_base_url: str = ""

    agent_input_cost_usd_per_million_tokens: float = Field(default=0, ge=0, allow_inf_nan=False)
    agent_output_cost_usd_per_million_tokens: float = Field(default=0, ge=0, allow_inf_nan=False)
    # 默认零费率可能代表未配置; 显式启用后才把零当作已知免费价格。
    agent_dag_cost_rates_configured: bool = False
    agent_dag_diagnostics_enabled: bool = True

    async_task_runtime_revision: str = Field(
        default="local", pattern=r"^(local|git:[0-9a-f]{40}|sha256:[0-9a-f]{64})$"
    )
    async_task_role: Literal["inline", "api", "worker"] = "inline"
    # 持久化角色默认开启; inline 没有中央租约, 不能启用节点恢复。
    async_task_dag_recovery_enabled: bool = False
    async_task_poll_seconds: float = Field(default=1, ge=0.1, le=30)
    async_task_enabled: bool = False
    async_task_base_url: str = "http://localhost:8086"
    async_task_worker_id: str = ""
    async_task_worker_jwt_header: str = Field(
        default="X-Async-Worker-Token",
        pattern=r"^[A-Za-z][A-Za-z0-9-]{0,63}$",
    )
    async_task_worker_jwt_secret: SecretStr = SecretStr("")
    async_task_worker_jwt_issuer: str = Field(
        default="platform-services",
        pattern=r"^\S{1,128}$",
    )
    async_task_worker_jwt_audience: str = Field(
        default="async-task-worker",
        pattern=r"^\S{1,128}$",
    )
    async_task_worker_jwt_key_id: str = Field(
        default="async-task-worker-v1",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )
    async_task_worker_jwt_ttl_seconds: int = Field(default=60, ge=30, le=120)
    async_task_lease_seconds: float = Field(default=60, gt=3, le=3600)
    async_task_heartbeat_seconds: float = Field(default=15, gt=0)
    async_task_max_concurrent: int = Field(default=8, ge=1, le=100)
    async_task_max_inflight: int = Field(default=100, ge=1, le=10_000)
    async_task_max_runtime_seconds: float = Field(default=240, gt=0, le=3600)
    async_task_drain_timeout_seconds: float = Field(default=30, gt=0, le=300)
    async_task_token_safety_seconds: float = Field(default=20, gt=0)
    async_task_connect_timeout_seconds: float = Field(default=1, gt=0)
    async_task_request_timeout_seconds: float = Field(default=5, gt=0)
    async_task_stream_idle_timeout_seconds: float = Field(default=30, gt=0, le=300)
    async_task_event_max_bytes: int = Field(default=262_144, ge=1024, le=1_048_576)
    async_task_progress_enabled: bool = True

    otel_enabled: bool = False
    otel_service_name: str = "agentscope-orchestrator"
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"

    @field_validator("internal_jwt_algorithm")
    @classmethod
    def validate_jwt_algorithm(cls, value: str) -> str:
        normalized = value.upper()
        if normalized not in {"HS256", "RS256"}:
            raise ValueError("INTERNAL_JWT_ALGORITHM must be HS256 or RS256")
        return normalized

    @field_validator(
        "agent_max_tokens",
        "agent_timeout_seconds",
        "agent_model_max_output_tokens",
    )
    @classmethod
    def validate_finite_agent_limit(
        cls,
        value: int | float,
        info: ValidationInfo,
    ) -> int | float:
        if value <= 0:
            env_name = (info.field_name or "agent_limit").upper()
            raise ValueError(f"{env_name} must be greater than zero")
        return value

    @model_validator(mode="after")
    def validate_orchestrator_limits(self) -> "Settings":
        """按角色解析缺省开关, 再校验依赖; 显式关闭不会被默认值覆盖。"""
        if self.async_task_role != "inline":
            if "async_task_dag_recovery_enabled" not in self.model_fields_set:
                self.async_task_dag_recovery_enabled = True
            if "agent_dag_optimization_enabled" not in self.model_fields_set:
                self.agent_dag_optimization_enabled = True
        if self.agent_dag_max_estimated_usd and (
            not self.agent_dag_cost_rates_configured
            or min(
                self.agent_input_cost_usd_per_million_tokens,
                self.agent_output_cost_usd_per_million_tokens,
            )
            <= 0
            or self.effective_dag_token_limit < 1
        ):
            raise ValueError("DAG cost cap requires positive upper-bound rates and capacity")
        if self.nexus_pinned_model and not self.nexus_bindings:
            raise ValueError("Nexus model pin requires project bindings")
        target = urlsplit(self.nexus_base_url)
        if self.nexus_bindings and (
            target.scheme not in {"http", "https"}
            or not target.hostname
            or target.username is not None
            or target.query
            or target.fragment
            or target.path not in {"/v1", "/v1/"}
            or self.gateway_standby_model
        ):
            raise ValueError(
                "Nexus requires an explicit gateway endpoint and no automatic failover"
            )
        if self.gateway_standby_model and (
            not self.gateway_circuit_threshold or self.gateway_standby_model == self.gateway_model
        ):
            raise ValueError("standby requires a distinct gateway alias and an active circuit")
        if self.gateway_circuit_threshold and (
            self.agent_model_max_retries or self.agent_planner_max_retries
        ):
            raise ValueError("gateway circuit requires fail-once model calls")
        capacity_url = self.agent_dag_capacity_redis_url.get_secret_value()
        if capacity_url and (
            not self.agent_dag_optimization_enabled
            or not capacity_url.startswith(("redis://", "rediss://"))
        ):
            raise ValueError("shared DAG capacity requires optimized workers and Redis URL")
        if self.token_budget_fallback_output_tokens and (
            not self.token_budget_enabled
            or self.token_budget_fallback_output_tokens >= self.token_budget_max_output_tokens
        ):
            raise ValueError("fallback requires active token budget and a lower output limit")
        if self.agent_dag_optimization_enabled and (
            self.agent_dag_max_inflight_workers < self.agent_dag_max_parallel_workers
            or self.agent_dag_tenant_max_inflight_workers < self.agent_dag_tenant_max_workers
            or self.agent_dag_tenant_max_inflight_workers > self.agent_dag_max_inflight_workers
        ):
            raise ValueError("DAG inflight capacity must cover workers and bound tenant capacity")
        if self.agent_dag_optimization_enabled and (
            self.agent_model_max_retries or self.agent_planner_max_retries
        ):
            raise ValueError("optimized DAG requires fail-once model calls")
        if self.http_max_keepalive_connections > self.http_max_connections:
            raise ValueError("HTTP_MAX_KEEPALIVE_CONNECTIONS must not exceed HTTP_MAX_CONNECTIONS")
        if self.agent_voting_n > self.agent_voting_max_candidates:
            raise ValueError("AGENT_VOTING_N must not exceed AGENT_VOTING_MAX_CANDIDATES")
        if self.async_task_heartbeat_seconds * 3 > self.async_task_lease_seconds:
            raise ValueError(
                "ASYNC_TASK_HEARTBEAT_SECONDS must not exceed one third of ASYNC_TASK_LEASE_SECONDS"
            )
        if self.async_task_max_inflight < self.async_task_max_concurrent:
            raise ValueError(
                "ASYNC_TASK_MAX_INFLIGHT must not be less than ASYNC_TASK_MAX_CONCURRENT"
            )
        if self.async_task_token_safety_seconds <= self.async_task_request_timeout_seconds:
            raise ValueError(
                "ASYNC_TASK_TOKEN_SAFETY_SECONDS must exceed ASYNC_TASK_REQUEST_TIMEOUT_SECONDS"
            )
        # 非 Docker 启动也按已提供的依赖启用记忆, 显式关闭或留空优先。
        if "memory_chat_enabled" not in self.model_fields_set:
            self.memory_chat_enabled = self.agent_session_store == "redis"
        if self.memory_chat_enabled and self.memory_profile_url:
            if "memory_auto_extract_enabled" not in self.model_fields_set:
                self.memory_auto_extract_enabled = True
            if "memory_qdrant_url" not in self.model_fields_set:
                self.memory_qdrant_url = "http://localhost:6333"
        if (
            self.memory_auto_extract_enabled or self.memory_qdrant_url
        ) and not self.memory_profile_url:
            raise ValueError("memory extensions require a profile service")
        if self.memory_scopes_enabled and not (
            self.memory_profile_url and self.internal_jwt_secret.get_secret_value()
        ):
            raise ValueError("scoped memory requires profile URL and internal JWT secret")
        if (self.memory_index_write or self.memory_index_read) and not (
            self.memory_chat_enabled and self.memory_profile_url and self.memory_qdrant_url
        ):
            raise ValueError("persistent index requires memory chat, profile and qdrant")
        if self.memory_qdrant_url and (
            not self.memory_embedding_model.strip()
            or not self.memory_qdrant_url.startswith(("http://", "https://"))
        ):
            raise ValueError("Qdrant requires HTTP URL and embedding model alias")
        if self.memory_auto_extract_enabled and self.agent_planner_max_retries:
            raise ValueError("automatic memory extraction requires fail-once generation")
        if self.memory_chat_enabled and self.agent_session_store != "redis":
            raise ValueError("memory chat requires redis session storage")
        if self.memory_profile_url and not self.memory_profile_url.startswith(
            ("http://", "https://")
        ):
            raise ValueError("memory profile requires an internal HTTP base URL")
        if self.agent_session_lease_seconds >= self.agent_session_ttl_seconds:
            raise ValueError(
                "AGENT_SESSION_LEASE_SECONDS must be less than AGENT_SESSION_TTL_SECONDS"
            )
        if (
            self.agent_session_store == "redis"
            and not self.agent_session_redis_url.get_secret_value().startswith(
                ("redis://", "rediss://")
            )
        ):
            raise ValueError(
                "AGENT_SESSION_REDIS_URL must use redis or rediss when session store is redis"
            )
        if self.async_task_dag_recovery_enabled and (
            self.async_task_role == "inline" or not self.agent_dag_optimization_enabled
        ):
            raise ValueError("DAG recovery requires durable role and DAG optimization")
        if self.async_task_role != "inline":
            if self.app_env == "production" and self.async_task_runtime_revision == "local":
                raise ValueError("durable production requires ASYNC_TASK_RUNTIME_REVISION")
            if not self.async_task_enabled:
                raise ValueError("durable async roles require ASYNC_TASK_ENABLED=true")
            if any(
                (
                    self.agent_refund_start_enabled,
                    self.agent_mcp_enabled,
                    self.agent_browser_enabled,
                    self.agent_code_exec_enabled,
                )
            ):
                raise ValueError("durable roles require external/write tools disabled")
        if self.async_task_enabled:
            worker_id = self.async_task_worker_id.strip()
            if (
                not worker_id
                or len(worker_id) > 128
                or not all(char.isalnum() or char in "._-" for char in worker_id)
            ):
                raise ValueError(
                    "ASYNC_TASK_WORKER_ID must be a stable service identity "
                    "when async tasks are enabled"
                )
            worker_secret = self.async_task_worker_jwt_secret.get_secret_value()
            if len(worker_secret.encode("utf-8")) < 32:
                raise ValueError(
                    "ASYNC_TASK_WORKER_JWT_SECRET must contain at least 32 bytes "
                    "when async tasks are enabled"
                )
            shared_worker_secrets = {
                self.internal_jwt_secret.get_secret_value(),
                self.agent_confirmation_secret.get_secret_value(),
                self.agent_downstream_jwt_secret.get_secret_value(),
            }
            shared_worker_secrets.discard("")
            if worker_secret in shared_worker_secrets:
                raise ValueError(
                    "ASYNC_TASK_WORKER_JWT_SECRET must not reuse internal, confirmation, "
                    "or downstream secrets"
                )
        if self.agent_mcp_enabled:
            if not self.agent_mcp_url.strip():
                raise ValueError("AGENT_MCP_URL is required when AGENT_MCP_ENABLED=true")
            if not self.agent_mcp_url.startswith(("http://", "https://")):
                raise ValueError("AGENT_MCP_URL must use http or https")
            if not self.agent_mcp_tools:
                raise ValueError(
                    "AGENT_MCP_TOOLS_JSON must contain an explicit allowlist when MCP is enabled"
                )
        if self.agent_browser_enabled:
            if not self.agent_browser_sandbox_url.startswith(("http://", "https://")):
                raise ValueError(
                    "AGENT_BROWSER_SANDBOX_URL must use http or https when Browser is enabled"
                )
            if not self.agent_browser_allowed_hosts:
                raise ValueError(
                    "AGENT_BROWSER_ALLOWED_HOSTS_JSON must be non-empty when Browser is enabled"
                )
        if self.agent_code_exec_enabled and not self.agent_code_sandbox_url.startswith(
            ("http://", "https://")
        ):
            raise ValueError(
                "AGENT_CODE_SANDBOX_URL must use http or https when code execution is enabled"
            )
        if self.agent_refund_dispatch_enabled:
            secret = self.refund_dispatch_secret.get_secret_value()
            if (
                not self.agent_refund_start_enabled
                or len(secret.encode()) < 32
                or secret
                in {
                    self.agent_confirmation_secret.get_secret_value(),
                    self.internal_jwt_secret.get_secret_value(),
                    self.agent_downstream_jwt_secret.get_secret_value(),
                }
            ):
                raise ValueError(
                    "refund dispatch requires refund_start and an independent 32-byte secret"
                )
        write_tools_enabled = (
            self.agent_refund_start_enabled
            or self.agent_browser_enabled
            or self.agent_code_exec_enabled
            or (
                self.agent_mcp_enabled
                and any(not binding.metadata.read_only for binding in self.agent_mcp_tools)
            )
        )
        external_tools_enabled = (
            self.agent_mcp_enabled or self.agent_browser_enabled or self.agent_code_exec_enabled
        )
        if external_tools_enabled:
            downstream_secret = self.agent_downstream_jwt_secret.get_secret_value()
            if len(downstream_secret.encode("utf-8")) < 32:
                raise ValueError(
                    "AGENT_DOWNSTREAM_JWT_SECRET must contain at least 32 bytes "
                    "when an external tool provider is enabled"
                )
            shared_secrets = {
                self.internal_jwt_secret.get_secret_value(),
                self.agent_confirmation_secret.get_secret_value(),
            }
            shared_secrets.discard("")
            if downstream_secret in shared_secrets:
                raise ValueError(
                    "AGENT_DOWNSTREAM_JWT_SECRET must not reuse internal or confirmation secrets"
                )
            audiences = {
                self.agent_mcp_audience,
                self.agent_browser_audience,
                self.agent_code_audience,
            }
            if len(audiences) != 3:
                raise ValueError("external tool provider audiences must be distinct")
        if write_tools_enabled:
            if len(self.agent_confirmation_secret.get_secret_value().encode("utf-8")) < 32:
                raise ValueError(
                    "AGENT_CONFIRMATION_SECRET must contain at least 32 bytes "
                    "when write tools are enabled"
                )
            if not self.agent_confirmation_issuer.strip():
                raise ValueError("AGENT_CONFIRMATION_ISSUER is required")
            if not self.agent_confirmation_audience.strip():
                raise ValueError("AGENT_CONFIRMATION_AUDIENCE is required")
            if not self.agent_confirmation_key_id.strip():
                raise ValueError("AGENT_CONFIRMATION_KEY_ID is required")
            if (
                self.app_env.strip().casefold() in {"prod", "production"}
                and self.agent_confirmation_replay_store != "redis"
            ):
                raise ValueError(
                    "AGENT_CONFIRMATION_REPLAY_STORE must be redis in production "
                    "when write tools are enabled"
                )
        if (
            self.agent_confirmation_replay_store == "redis"
            and not self.agent_confirmation_redis_url.get_secret_value().startswith(
                ("redis://", "rediss://")
            )
        ):
            raise ValueError(
                "AGENT_CONFIRMATION_REDIS_URL must use redis or rediss when replay store is redis"
            )
        if (
            self.app_env.strip().casefold() in {"prod", "production"}
            and self.agent_session_store != "redis"
        ):
            raise ValueError("AGENT_SESSION_STORE must be redis in production")
        # 生产配置误关鉴权时直接拒绝启动, 避免业务请求降级为 anonymous 租户。
        if self.app_env.strip().casefold() in {"prod", "production"} and not (
            self.internal_auth_required
        ):
            raise ValueError("INTERNAL_AUTH_REQUIRED must be true in production")
        return self

    @property
    def agent_chaining_steps(self) -> tuple[ChainStepDefinition, ...]:
        adapter = TypeAdapter(list[ChainStepDefinition])
        return tuple(adapter.validate_json(self.agent_chaining_steps_json))

    @property
    def agent_write_tools_enabled(self) -> bool:
        return (
            self.agent_refund_start_enabled
            or self.agent_browser_enabled
            or self.agent_code_exec_enabled
            or (
                self.agent_mcp_enabled
                and any(not binding.metadata.read_only for binding in self.agent_mcp_tools)
            )
        )

    @property
    def agent_mcp_tools(self) -> tuple[McpToolBinding, ...]:
        adapter = TypeAdapter(list[McpToolBinding])
        bindings = tuple(adapter.validate_json(self.agent_mcp_tools_json))
        if len(bindings) > 16:
            raise ValueError("AGENT_MCP_TOOLS_JSON supports at most 16 tools")
        local_names = [binding.metadata.name for binding in bindings]
        if len(local_names) != len(set(local_names)):
            raise ValueError("AGENT_MCP_TOOLS_JSON contains duplicate local tool names")
        remote_names = [binding.remote_name for binding in bindings]
        if len(remote_names) != len(set(remote_names)):
            raise ValueError("AGENT_MCP_TOOLS_JSON contains duplicate remote tool names")
        return bindings

    @property
    def agent_browser_allowed_hosts(self) -> tuple[str, ...]:
        adapter = TypeAdapter(list[str])
        values = tuple(
            item.strip().casefold()
            for item in adapter.validate_json(self.agent_browser_allowed_hosts_json)
        )
        if len(values) > 64:
            raise ValueError("AGENT_BROWSER_ALLOWED_HOSTS_JSON supports at most 64 hosts")
        if any(
            not value
            or "/" in value
            or ":" in value
            or value.startswith(".")
            or value.endswith(".")
            for value in values
        ):
            raise ValueError("AGENT_BROWSER_ALLOWED_HOSTS_JSON contains an invalid hostname")
        if len(values) != len(set(values)):
            raise ValueError("AGENT_BROWSER_ALLOWED_HOSTS_JSON contains duplicate hosts")
        return values

    @cached_property
    def model_circuit(self) -> ModelCircuit:
        """同一运行配置构建的短生命周期模型共用熔断状态。"""
        return ModelCircuit(
            self.gateway_model,
            self.gateway_standby_model,
            self.gateway_circuit_threshold,
            self.gateway_circuit_recovery_seconds,
        )

    @model_validator(mode="after")
    def validate_shared_budget(self) -> "Settings":
        if self.token_budget_enabled:
            secret = self.token_budget_service_secret.get_secret_value()
            if len(secret.encode("utf-8")) < 32:
                raise ValueError("TOKEN_BUDGET_SERVICE_SECRET must contain at least 32 bytes")
            if secret in {
                self.internal_jwt_secret.get_secret_value(),
                self.agent_confirmation_secret.get_secret_value(),
                self.agent_downstream_jwt_secret.get_secret_value(),
                self.async_task_worker_jwt_secret.get_secret_value(),
            }:
                raise ValueError("TOKEN_BUDGET_SERVICE_SECRET must be a dedicated credential")
            if not self.token_budget_base_url.startswith(("http://", "https://")):
                raise ValueError("TOKEN_BUDGET_BASE_URL must use http or https")
        return self

    @cached_property
    def nexus_projects(self) -> NexusBindings:
        # 摘要和所有模型共享同一份实例快照, 禁止文件热替换造成任务中途改绑。
        return NexusBindings(self.nexus_bindings)

    @property
    def nexus_routes(self) -> list[tuple[str, str, str]]:
        return self.nexus_projects.routes()

    @property
    def effective_dag_token_limit(self) -> int:
        # 使用允许模型的最高单价换算保守预留。沿用持久化 Token 计数, 恢复和重规划不重置。
        if not self.agent_dag_max_estimated_usd:
            return self.agent_dag_max_reserved_tokens
        rate = max(
            self.agent_input_cost_usd_per_million_tokens,
            self.agent_output_cost_usd_per_million_tokens,
        )
        if rate <= 0:
            return 0
        cap = Decimal(str(self.agent_dag_max_estimated_usd)) * 1_000_000 / Decimal(str(rate))
        return min(int(cap), self.agent_dag_max_reserved_tokens)

    @property
    def chat_base_url(self) -> str:
        return self.nexus_base_url if self.nexus_bindings else self.gateway_base_url

    @property
    def agent_enabled(self) -> bool:
        return bool(self.nexus_bindings or self.gateway_api_key.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()
