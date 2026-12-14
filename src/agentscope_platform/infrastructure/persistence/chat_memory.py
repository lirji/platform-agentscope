"""使用独立键空间保存对话。短租约覆盖生成, 所有写入都核对持有者。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from math import ceil
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from agentscope_platform.application.chat_memory import (
    History,
    MemoryConflict,
    MemoryUnavailable,
    Turn,
)
from agentscope_platform.core.config import Settings

_SAVE = """
if redis.call('GET',KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET',KEYS[2],ARGV[2],'EX',ARGV[3])
return 1
"""
_RELEASE = """
if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) end
return 0
"""


class RedisChatHistory:
    def __init__(self, settings: Settings) -> None:
        self._client = Redis.from_url(
            settings.agent_session_redis_url.get_secret_value(),
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        self._prefix = settings.agent_session_redis_namespace + ":chat:v1:"
        self._ttl = settings.agent_session_ttl_seconds
        self._lease = ceil(settings.agent_timeout_seconds) + 30

    def _key(self, key: str) -> str:
        return self._prefix + "{" + key + "}"

    @asynccontextmanager
    async def turn(self, key: str) -> AsyncIterator[Turn]:
        data = self._key(key)
        lock = data + ":lock"
        owner = uuid4().hex

        async def save(history: History) -> None:
            if not await self._client.eval(
                _SAVE, 2, lock, data, owner, history.model_dump_json(), self._ttl
            ):
                raise MemoryConflict

        try:
            if not await self._client.set(lock, owner, nx=True, ex=self._lease):
                raise MemoryConflict
            try:
                raw = await self._client.get(data)
                history = History.model_validate_json(raw) if raw is not None else History()
                yield Turn(history, save)
            finally:
                try:
                    await self._client.eval(_RELEASE, 1, lock, owner)
                except (RedisError, OSError):
                    # 已提交的回复不因释放失败而重放。租约到期自动清理。
                    pass
        except (RedisError, OSError, ValueError) as exc:
            raise MemoryUnavailable from exc

    async def clear(self, key: str) -> None:
        # 删除租约同时使正在运行的旧请求无法回写清空前的历史。
        data = self._key(key)
        try:
            await self._client.delete(data, data + ":lock")
        except (RedisError, OSError) as exc:
            raise MemoryUnavailable from exc

    async def close(self) -> None:
        await self._client.aclose()
