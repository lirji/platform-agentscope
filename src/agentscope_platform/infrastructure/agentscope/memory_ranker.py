"""Qdrant 仅对本轮授权集合排序。正文、租户以及用户标识均不写入向量库。"""

import asyncio
import json
import logging
import math
from hashlib import sha256
from time import perf_counter
from uuid import UUID, uuid4

import httpx
from opentelemetry import metrics

from agentscope_platform.application.chat_memory import MemoryUnavailable
from agentscope_platform.application.memory_ranking import hybrid_order
from agentscope_platform.core.config import Settings
from agentscope_platform.domain.agent import RunContext
from agentscope_platform.infrastructure.agentscope.budget_model import (
    BudgetAuthorityClient,
    ModelBudgetError,
)

log = logging.getLogger(__name__)
_events = metrics.get_meter("agentscope_platform.memory").create_counter("agent_memory_ranking")


_latency = metrics.get_meter("agentscope_platform.memory").create_histogram(
    "agent_memory_rank_duration_ms", unit="ms"
)


class MemoryRanker:
    """独立凭据与连接池。授权标识约束查询范围, 绝不从命中载荷读取记忆。"""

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
        self.index_slots = asyncio.Semaphore(2)
        model = sha256(settings.memory_embedding_model.encode()).hexdigest()[:20]
        self.collection = (
            settings.memory_qdrant_url.rstrip("/") + "/collections/agent_memory_v2_" + model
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

    async def nearest(
        self, query: str, facts: list[str], context: RunContext, record_ids: list[int]
    ) -> list[float]:
        """只查询本人的已授权点。缺索引时管理页明确报错, 不伪造相似度。"""
        if not self.settings.memory_index_read or self.slots.locked():
            raise MemoryUnavailable
        try:
            async with self.slots, asyncio.timeout(6):
                return await self._scores(query, facts, context, record_ids)
        except (
            httpx.HTTPError,
            TimeoutError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            ModelBudgetError,
        ) as exc:
            raise MemoryUnavailable from exc

    async def _scores(
        self, query: str, facts: list[str], context: RunContext, record_ids: list[int]
    ) -> list[float]:
        ids = list(self._points(context, record_ids, facts)[1])
        vector = (await self._vectors([query], context))[0]
        reply = await self.qdrant.post(
            self.collection + "/points/query",
            json={
                "query": vector,
                "filter": {"must": [{"has_id": ids}]},
                "limit": len(ids),
                "with_payload": False,
                "with_vector": False,
                "params": {"exact": True},
            },
        )
        hits = reply.raise_for_status().json()["result"]["points"]
        scores = {hit["id"]: hit["score"] for hit in hits}
        if (
            len(hits) != len(ids)
            or set(scores) != set(ids)
            or any(
                type(score) not in (float, int) or not -1.0001 <= score <= 1.0001
                for score in scores.values()
            )
        ):
            raise ValueError("invalid or incomplete index")
        return [scores[key] for key in ids]

    async def rank(
        self, query: str, facts: list[str], context: RunContext, record_ids: list[int] | None = None
    ) -> list[str]:
        """不可用、超预算或拥塞时保留 Java 给出的新近顺序, 不重试模型。"""
        if len(facts) < 2 or not query.strip():
            return facts
        if self.slots.locked():
            _events.add(1, {"status": "busy"})
            return facts
        mode = (
            self.settings.memory_index_ranking if self.settings.memory_index_read else "temporary"
        )
        started = perf_counter()
        try:
            async with self.slots, asyncio.timeout(6):
                if self.settings.memory_index_read:
                    if record_ids is None:
                        return facts
                    aligned = await self._scores(query, facts, context, record_ids)
                    if mode == "hybrid":
                        # 大画像的分词可能阻塞事件循环。复用已有并发上限, 不按条创建任务。
                        if sum(map(len, facts)) > 65536:
                            order = await asyncio.to_thread(hybrid_order, query, facts, aligned)
                        else:
                            order = hybrid_order(query, facts, aligned)
                        ranked = [facts[i] for i in order]
                    else:
                        ranked = [
                            facts[i] for i in sorted(range(len(facts)), key=lambda i: -aligned[i])
                        ]
                    _events.add(1, {"status": "indexed", "mode": mode})
                    return ranked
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
            _events.add(1, {"status": "fallback", "mode": mode})
            return facts
        finally:
            _latency.record((perf_counter() - started) * 1000, {"mode": mode})

    @staticmethod
    def _points(
        context: RunContext, ids: list[int], facts: list[str]
    ) -> tuple[str, dict[str, str]]:
        """所有者、记录号和正文共同决定点标识。置顶不重算, 正文修改立即隔离旧点。"""
        identity = context.identity
        owner = sha256(json.dumps([identity.tenant_id, identity.user_id]).encode()).hexdigest()
        points = {}
        for record, fact in zip(ids, facts, strict=True):
            digest = sha256(f"{owner}/{record}/{fact}".encode()).digest()
            points[str(UUID(bytes=digest[:16], version=4))] = fact
        return owner, points

    async def sync(self, ids: list[int], facts: list[str], context: RunContext) -> bool:
        """优先删除失效点。每次最多新增一批, 下一轮从 Qdrant 实际结果续跑。"""
        if self.index_slots.locked():
            raise MemoryUnavailable
        try:
            async with self.index_slots, asyncio.timeout(10):
                return await self._reconcile(ids, facts, context)
        except (
            httpx.HTTPError,
            TimeoutError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            ModelBudgetError,
        ) as exc:
            _events.add(1, {"status": "sync_failed"})
            raise MemoryUnavailable from exc

    async def _reconcile(self, ids: list[int], facts: list[str], context: RunContext) -> bool:
        owner, desired = self._points(context, ids, facts)
        base = self.collection + "/points"
        reply = await self.qdrant.post(
            base + "/scroll",
            json={
                "filter": {"must": [{"key": "owner", "match": {"value": owner}}]},
                "limit": 1001,
                "with_payload": False,
                "with_vector": False,
            },
        )
        existing: set[str] = set()
        if reply.status_code != 404:
            result = reply.raise_for_status().json()["result"]
            existing = {point["id"] for point in result["points"]}
            stale = existing.difference(desired)
            if stale:
                deleted = await self.qdrant.post(
                    base + "/delete?wait=true", json={"points": sorted(stale)}
                )
                deleted.raise_for_status()
            if result.get("next_page_offset") is not None:
                return False
        missing = [key for key in desired if key not in existing]
        if not missing:
            return True
        batch = missing[:10]
        vectors = await self._vectors([desired[key] for key in batch], context)
        if reply.status_code == 404:
            created = await self.qdrant.put(
                self.collection, json={"vectors": {"size": len(vectors[0]), "distance": "Cosine"}}
            )
            if created.status_code != 409:
                created.raise_for_status()
        points = [
            {"id": key, "vector": vector, "payload": {"owner": owner}}
            for key, vector in zip(batch, vectors, strict=True)
        ]
        write = await self.qdrant.put(base + "?wait=true", json={"points": points})
        write.raise_for_status()
        _events.add(len(points), {"status": "synced"})
        return len(missing) == len(batch)
