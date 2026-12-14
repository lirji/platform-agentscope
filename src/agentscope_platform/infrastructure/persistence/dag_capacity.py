"""跨进程 DAG worker 准入。租约覆盖整个 DAG 截止时间并预留取消清理窗口。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from math import ceil
from uuid import uuid4

from opentelemetry import metrics
from redis.asyncio import Redis
from redis.exceptions import RedisError

from agentscope_platform.application.dag_scheduler import DagCapacityExceeded

# 每组最多 32 个活跃成员。单键脚本一次完成过期回收、两级检查和占位。
_ACQUIRE = """
local t = redis.call('TIME')
local now = t[1]*1000 + math.floor(t[2]/1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local members = redis.call('ZRANGE', KEYS[1], 0, -1)
local count = 0
for _, member in ipairs(members) do
    if string.sub(member, 1, 64) == ARGV[1] then count = count + 1 end
end
if count >= tonumber(ARGV[4]) then return 1 end
if #members >= tonumber(ARGV[3]) then return 2 end
redis.call('ZADD', KEYS[1], now + ARGV[5], ARGV[2])
local last = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
redis.call('PEXPIREAT', KEYS[1], last[2])
return 0
"""

_events = metrics.get_meter("agentscope_platform.dag").create_counter(
    "agent_dag_shared_capacity_events"
)


class RedisDagCapacity:
    """各副本使用相同命名空间和上限。Redis 异常时拒绝新任务。"""

    def __init__(
        self, url: str, namespace: str, total: int, per_tenant: int, timeout: float
    ) -> None:
        self._client = Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1)
        self._key = f"agentscope:dag:capacity:v1:{namespace}"
        self._limits = (total, per_tenant, ceil((timeout + 30) * 1000))

    @asynccontextmanager
    async def acquire(self, tenant_id: str) -> AsyncIterator[None]:
        """只释放本次持有的成员, 进程崩溃或释放失败由租约回收。"""
        digest = sha256(tenant_id.encode()).hexdigest()
        member = f"{digest}:{uuid4().hex}"
        try:
            async with asyncio.timeout(2):
                result = await self._client.eval(
                    _ACQUIRE, 1, self._key, digest, member, *self._limits
                )
        except (RedisError, OSError, ValueError):
            _events.add(1, {"decision": "unavailable"})
            raise DagCapacityExceeded("shared capacity unavailable") from None
        if result != 0:
            reason = {1: "tenant", 2: "global"}.get(result, "unavailable")
            _events.add(1, {"decision": reason})
            raise DagCapacityExceeded(f"shared capacity rejected: {reason}")
        try:
            _events.add(1, {"decision": "admitted"})
            yield
        finally:
            try:
                async with asyncio.timeout(2):
                    await self._client.zrem(self._key, member)
            except (RedisError, OSError, ValueError):
                # 工作已经结束, 释放失败不能导致业务重放。
                _events.add(1, {"decision": "release_failed"})

    async def close(self) -> None:
        await self._client.aclose()
