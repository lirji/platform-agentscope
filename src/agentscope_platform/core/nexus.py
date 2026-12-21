"""绑定来自应用专用 Secret。精确匹配, 不允许回落到共享密钥。"""

import re
from pathlib import Path
from uuid import uuid4

from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import SecretStr

from agentscope_platform.core.context import current_run_context


class NexusBindings:
    def __init__(self, filename: str):
        self._projects: dict[tuple[str, str], tuple[str, SecretStr]] = {}
        for line in Path(filename).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) == 3:
                parts.append("*")
            if (
                len(parts) != 4
                or parts[3]
                not in {
                    "*",
                    "chat-fast",
                    "chat-standard",
                    "chat-default",
                    "chat-reasoning",
                    "chat-judge",
                    "nexus-chat",
                }
                or not parts[0]
                or parts[0] != parts[0].strip()
                or parts[0] == "anonymous"
                or (parts[0], parts[3]) in self._projects
                or not re.fullmatch(r"[1-9][0-9]{0,8}", parts[1])
                or not re.fullmatch(r"[!-~]{1,512}", parts[2])
            ):
                raise ValueError("invalid Nexus binding")
            self._projects[parts[0], parts[3]] = (parts[1], SecretStr(parts[2]))
        if not self._projects:
            raise ValueError("empty Nexus bindings")

    def routes(self) -> list[tuple[str, str, str]]:
        # 恢复校验只关心租户、别名和项目。凭据轮换不改变执行身份。
        return sorted(
            (tenant, project, model) for (tenant, model), (project, _) in self._projects.items()
        )

    def resolve(self, model: str) -> tuple[SecretStr, dict[str, str]]:
        tenant = current_run_context().identity.tenant_id
        found = self._projects.get((tenant, model)) or self._projects.get((tenant, "*"))
        if not found:
            raise ValueError("missing Nexus binding")
        project, key = found
        headers = {
            "X-Expected-Project": project,
            "Idempotency-Key": str(uuid4()),
            "X-Nexus-Cache": "off",
        }
        trace.get_current_span().add_event(
            "nexus.requested",
            attributes={"nexus.project": project, "nexus.request_key": headers["Idempotency-Key"]},
        )
        TraceContextTextMapPropagator().inject(headers)
        return key, headers
