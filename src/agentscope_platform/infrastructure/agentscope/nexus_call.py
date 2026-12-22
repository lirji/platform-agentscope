"""用原绑定查询未知用量。文件只承载脱敏对账事件, 不能用于恢复模型正文。"""

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import openai
from agentscope.model import ChatResponse, FinishedReason
from pydantic import SecretStr

from agentscope_platform.core.context import current_run_context


def tag(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class NexusCall:
    """一个模型调用一份事件。只在完整用量确认后通过原预留回调结算。"""

    def __init__(self, directory: str, step: str, headers: dict[str, str]) -> None:
        context = current_run_context()
        actor = context.identity
        self.directory = Path(directory) if directory else None
        self.key = str(UUID(headers["Idempotency-Key"]))
        parent = headers.get("traceparent", "").split("-")
        self.data: dict[str, Any] = {
            "key": self.key,
            "at": time.time_ns() // 1_000_000,
            "project": int(headers["X-Expected-Project"]),
            "app": "agentscope",
            "step": step,
            "tenant": tag(actor.tenant_id),
            "user": tag(actor.tenant_id + "/" + actor.user_id),
            "run": tag(parent[1] if len(parent) == 4 else context.trace_id or self.key),
            "outcome": "UNCONFIRMED",
        }
        if actor.department:
            self.data["department"] = tag(actor.tenant_id + "/" + actor.department)
        self.settle: Callable[[int], Awaitable[None]] | None = None
        self.sent = False

    def record_headers(self, headers: httpx.Headers) -> None:
        request = headers.get("X-Request-Id", "")
        model = headers.get("X-Nexus-Model", "")
        revision = headers.get("X-Route-Revision", "")
        if re.fullmatch("[0-9a-f-]{36}", request):
            self.data["request"] = request
        if re.fullmatch("[a-zA-Z0-9._/-]{1,128}", model):
            self.data["model"] = model
        if re.fullmatch("[1-9][0-9]{0,17}", revision):
            self.data["revision"] = int(revision)

    def _write(self) -> None:
        if self.directory:
            with tempfile.NamedTemporaryFile(dir=self.directory, delete=False, mode="w") as fh:
                try:
                    json.dump(self.data, fh)
                    fh.flush()
                    os.replace(fh.name, self.directory / (self.key + ".json"))
                finally:
                    Path(fh.name).unlink(missing_ok=True)

    async def start(self) -> None:
        if self.directory:
            await asyncio.to_thread(self._write)
        self.sent = True

    async def _save(self) -> None:
        if self.directory:
            try:
                await asyncio.to_thread(self._write)
            except OSError:
                logging.getLogger(__name__).warning("推理回执待核 %s", self.key)

    async def received(self, response: ChatResponse) -> None:
        self.data["delivered"] = True
        usage = response.usage
        if (
            usage
            and min(usage.input_tokens, usage.output_tokens) >= 0
            and response.get("finished_reason") == FinishedReason.COMPLETED
        ):
            self.data.update(
                outcome="SUCCEEDED", input=usage.input_tokens, output=usage.output_tokens
            )
        await self._save()

    async def recover(
        self, base: str, key: SecretStr, exc: Exception, client: httpx.AsyncClient | None = None
    ) -> None:
        if not self.sent:
            return
        self.data["delivered"] = False
        try:
            if (
                isinstance(exc, openai.APIStatusError)
                and exc.status_code < 500
                and exc.status_code != 409
            ):
                return
            headers = {
                "Authorization": "Bearer " + key.get_secret_value(),
                "X-Expected-Project": str(self.data["project"]),
                "Idempotency-Key": self.key,
            }
            url = base.rstrip("/") + "/requests/by-key"
            async with asyncio.timeout(2):
                if client is None:
                    async with httpx.AsyncClient(trust_env=False) as own:
                        reply = await own.get(url, headers=headers)
                else:
                    reply = await client.get(url, headers=headers, follow_redirects=False)
            if reply.status_code != 200 or len(reply.content) > 16384:
                return
            row = reply.json()
            request = str(UUID(row["request"]))
            state = row["outcome"]
            if self.data.get("request", request) != request or state not in {
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
                "UNKNOWN",
                "UNCONFIRMED",
            }:
                return
            self.data.update(request=request, outcome=state)
            a, b = row.get("input_tokens"), row.get("output_tokens")
            if type(a) is int and type(b) is int and 0 <= min(a, b) <= max(a, b) <= 2147483647:
                self.data.update(input=a, output=b)
                if self.settle and state == "SUCCEEDED":
                    await self.settle(a + b)
        except Exception:
            logging.getLogger(__name__).warning("查单或结算未确认 %s", self.key)
        finally:
            await self._save()
