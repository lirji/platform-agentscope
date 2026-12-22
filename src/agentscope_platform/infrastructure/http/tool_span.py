"""用匿名任务标识连接推理回执和订单工具。时延与计费独立。"""

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import httpx
from opentelemetry import trace

from agentscope_platform.domain.agent import RunContext


def _save(folder: str, data: dict[str, str | int]) -> None:
    """仅在同一文件系统原子发布完整事件。"""
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
        try:
            temp.write(json.dumps(data).encode())
            temp.close()
            os.replace(temp.name, Path(folder) / (str(uuid4()) + ".span"))
        finally:
            Path(temp.name).unlink(missing_ok=True)


async def record_order(
    folder: str, context: RunContext, response: httpx.Response | None, start: int, clock: int
) -> None:
    """只采纳本次调用的固定指标, 不接收服务端标识、SQL、参数和自由文本。"""
    elapsed = (time.monotonic_ns() - clock) // 1000
    actor = context.identity

    def tag(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    # 与模型回执共用 W3C trace, 未启用采样时使用请求上下文。
    span = trace.get_current_span()
    active = span.get_span_context()
    row: dict[str, str | int] = {
        "tool": "order_query",
        "tenant": tag(actor.tenant_id),
        "user": tag(actor.tenant_id + "/" + actor.user_id),
        "run": tag(f"{active.trace_id:032x}" if active.is_valid else context.trace_id),
        "at": start,
        "durationUs": elapsed,
        "status": response.status_code if response is not None else 0,
    }
    if actor.department:
        row["department"] = tag(actor.tenant_id + "/" + actor.department)
    span.set_attribute("platform.run", row["run"])
    span.set_attribute("platform.tool.status", row["status"])
    if response is not None and response.headers.get("X-Trace-Id") == context.trace_id:
        match = re.fullmatch(
            r"order-store;dur=([0-9]{1,6})[.]([0-9]{3})", response.headers.get("Server-Timing", "")
        )
        if match:
            us = int(match[1]) * 1000 + int(match[2])
            if us <= elapsed:
                row["storeUs"] = us
                span.set_attribute("platform.order.store_us", us)
    if folder:
        try:
            await asyncio.to_thread(_save, folder, row)
        except OSError:
            logging.getLogger(__name__).warning("order span storage unavailable")
