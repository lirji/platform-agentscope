"""Qdrant 仅对本轮授权集合排序。正文、租户以及用户标识均不写入向量库。"""

import asyncio
import logging
import math
from uuid import uuid4

import httpx
from opentelemetry import metrics

from agentscope_platform.core.config import Settings
from agentscope_platform.domain.agent import RunContext
from agentscope_platform.infrastructure.agentscope.budget_model import (
    BudgetAuthorityClient,
    ModelBudgetError,
)

log = logging.getLogger(__name__)
_events = metrics.get_meter("agentscope_platform.memory").create_counter("agent_memory_ranking")


class MemoryRanker:
    """独立凭据与连接池。短时随机标识约束查询范围, 绝不从命中载荷读取记忆。"""

    def __init__(self, settings: Settings, *, embeddings: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self.embed = embeddings or httpx.AsyncClient(timeout=3, trust_env=False)
        self.owns_embed = embeddings is None
        key = settings.memory_qdrant_api_key.get_secret_value()
        self.qdrant = httpx.AsyncClient(
            base_url=settings.memory_qdrant_url.rstrip("/") + "/collections/agent_memory_v1/",
            headers={"api-key": key} if key else {},
            timeout=2,
            trust_env=False,
        )
        self.slots = asyncio.Semaphore(4)

    async def close(self) -> None:
        await self.qdrant.aclose()
        if self.owns_embed:
            await self.embed.aclose()

    async def _vectors(self, inputs: list[str], context: RunContext) -> list[list[float]]:
        size = sum(len(text.encode()) + 64 for text in inputs)
        if size > min(65536, self.settings.token_budget_max_input_bytes):
            raise ValueError("embedding input too large")
        # 兼容单次最多 10 条文本的网关。每批独立预留, 任一批失败即停止。
        vectors: list[list[float]] = []
        for start in range(0, len(inputs), 10):
            vectors.extend(await self._batch(inputs[start : start + 10], context))
        if any(len(row) != len(vectors[0]) for row in vectors):
            raise ValueError("embedding dimensions changed")
        return vectors

    async def _batch(self, inputs: list[str], context: RunContext) -> list[list[float]]:
        size = sum(len(text.encode()) + 64 for text in inputs)
        authority = BudgetAuthorityClient(self.settings)
        reservation = (
            await authority.reserve(context, size) if self.settings.token_budget_enabled else None
        )
        result = await self.embed.post(
            self.settings.gateway_base_url.rstrip("/") + "/embeddings",
            json={"model": self.settings.memory_embedding_model, "input": inputs},
            headers={"Authorization": "Bearer " + self.settings.gateway_api_key.get_secret_value()},
        )
        body = result.raise_for_status().json()
        if reservation:
            actual = body.get("usage", {}).get("total_tokens")
            if type(actual) is int and actual >= 0:
                await authority.settle(context, reservation, actual)
        rows = sorted(body["data"], key=lambda entry: entry["index"])
        if [row["index"] for row in rows] != list(range(len(inputs))):
            raise ValueError("embedding index mismatch")
        vectors = [row["embedding"] for row in rows]
        if any(
            not isinstance(v, list)
            or not 1 <= len(v) <= 4096
            or len(v) != len(vectors[0])
            or not all(math.isfinite(n) for n in v)
            or not any(v)
            for v in vectors
        ):
            raise ValueError("invalid vector")
        return vectors

    async def _search(self, vectors: list[list[float]], facts: list[str]) -> list[str]:
        ids = [str(uuid4()) for _ in facts]
        by_id = dict(zip(ids, facts, strict=True))
        points = [{"id": i, "vector": vector} for i, vector in zip(ids, vectors[1:], strict=True)]
        try:
            write = await self.qdrant.put("points?wait=true", json={"points": points})
            if write.status_code == 404:
                # 空卷首次写入时按实际维度建集合。并发创建允许冲突, 绝不重建已有集合。
                created = await self.qdrant.put(
                    str(self.qdrant.base_url).rstrip("/"),
                    json={"vectors": {"size": len(vectors[0]), "distance": "Cosine"}},
                )
                if created.status_code != 409:
                    created.raise_for_status()
                write = await self.qdrant.put("points?wait=true", json={"points": points})
            write.raise_for_status()
            reply = await self.qdrant.post(
                "points/query",
                json={
                    "query": vectors[0],
                    "filter": {"must": [{"has_id": ids}]},
                    "limit": len(ids),
                    "with_payload": False,
                    "with_vector": False,
                    "params": {"exact": True},
                },
            )
            hits = reply.raise_for_status().json()["result"]["points"]
            returned = [hit["id"] for hit in hits]
            if len(returned) != len(ids) or set(returned) != set(ids):
                raise ValueError("incomplete ranking")
            return [by_id[key] for key in returned]
        finally:
            # 即使写入回执丢失也尝试回收。只删除本请求生成的 UUID。
            try:
                async with asyncio.timeout(2):
                    cleanup = await self.qdrant.post(
                        "points/delete?wait=true", json={"points": ids}
                    )
                    cleanup.raise_for_status()
            except (httpx.HTTPError, TimeoutError):
                log.warning("memory vector cleanup failed")
                _events.add(1, {"status": "cleanup_failed"})

    async def rank(self, query: str, facts: list[str], context: RunContext) -> list[str]:
        """不可用、超预算或拥塞时保留 Java 给出的新近顺序, 不重试模型。"""
        if len(facts) < 2 or not query.strip():
            return facts
        if self.slots.locked():
            _events.add(1, {"status": "busy"})
            return facts
        try:
            async with self.slots, asyncio.timeout(6):
                vectors = await self._vectors([query, *facts], context)
                ranked = await self._search(vectors, facts)
                _events.add(1, {"status": "ranked"})
                return ranked
        except (
            httpx.HTTPError,
            TimeoutError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            ModelBudgetError,
        ):
            _events.add(1, {"status": "fallback"})
            return facts
