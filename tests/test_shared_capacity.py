import asyncio
import os
from urllib.parse import quote
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError

from agentscope_platform.application.dag_scheduler import DagCapacityExceeded, DagWorkerCapacity
from agentscope_platform.core.config import Settings
from agentscope_platform.infrastructure.persistence.dag_capacity import RedisDagCapacity


def test_shared_capacity_requires_optimized_workers():
    with pytest.raises(ValidationError, match="capacity"):
        Settings(_env_file=None, agent_dag_capacity_redis_url=SecretStr("redis://localhost"))


async def test_unavailable_store_never_admits_or_leaks_local_slots():
    store = RedisDagCapacity("redis://127.0.0.1:1", "offline", 2, 1, 1)
    capacity = DagWorkerCapacity(2, 1, shared=store.acquire)
    try:
        with pytest.raises(DagCapacityExceeded, match="unavailable"):
            async with capacity.acquire("tenant"):
                pytest.fail("unmetered work")
        assert not capacity._tenants
    finally:
        await store.close()


@pytest.mark.skipif(not os.getenv("DAG_REDIS_TEST_PASSWORD"), reason="requires local Redis")
async def test_two_replicas_share_tenant_and_global_capacity():
    url = (
        "redis://:"
        + quote(os.environ["DAG_REDIS_TEST_PASSWORD"], safe="")
        + "@127.0.0.1:"
        + str(int(os.getenv("DAG_REDIS_TEST_PORT", "46379")))
    )
    ns = uuid4().hex
    first, second = [RedisDagCapacity(url, ns, 2, 1, 1) for _ in range(2)]
    started = asyncio.Event()

    async def occupy():
        async with first.acquire("alpha"):
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(occupy())
    try:
        await asyncio.wait_for(started.wait(), 3)
        with pytest.raises(DagCapacityExceeded, match="tenant"):
            async with second.acquire("alpha"):
                pytest.fail()
        async with second.acquire("beta"):
            with pytest.raises(DagCapacityExceeded, match="global"):
                async with first.acquire("gamma"):
                    pytest.fail()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with second.acquire("alpha"):
            assert all(b"alpha" not in m for m in await first._client.zrange(first._key, 0, -1))
        # 同时争用同一租户槽位。两边都完成申请后才让成功者释放。
        barrier = asyncio.Barrier(2)

        async def compete(store):
            try:
                async with store.acquire("race"):
                    await barrier.wait()
                    return True
            except DagCapacityExceeded:
                await barrier.wait()
                return False

        winners = await asyncio.wait_for(asyncio.gather(compete(first), compete(second)), 5)
        assert sum(winners) == 1
        await first._client.zadd(first._key, {"stale": 1, "abandoned": 1})
        await first._client.expire(first._key, 10)
        async with second.acquire("beta"):
            assert await first._client.zcard(first._key) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await first.close()
        await second.close()
