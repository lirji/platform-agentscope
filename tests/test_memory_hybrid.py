"""相同向量快照双跑新旧排序。禁止引入授权集合以外的记录。"""

import json
from pathlib import Path

import httpx
import pytest

from agentscope_platform.application.chat_memory import ChatMemoryService, ChatRequest, Profile
from agentscope_platform.application.memory_ranking import hybrid_order
from agentscope_platform.infrastructure.agentscope.memory_ranker import MemoryRanker
from test_api import settings
from test_memory_extensions import Generator, Profiles, Store
from test_runner import context

BASE = Path(__file__).parents[1] / "eval" / "baseline"


def test_frozen_synthetic_cosines_recover_exact_key_without_losing_top_five():
    data = json.loads((BASE / "memory-hybrid.json").read_text())
    rows = json.loads((BASE / "memory-cosine.json").read_text())
    facts = data["factsNewestFirst"]
    assert len(facts) == 60 and len(rows) == 20
    baseline_hits = hybrid_hits = 0
    for (query, labels), scores in zip(data["queries"], rows, strict=True):
        old = sorted(range(len(facts)), key=lambda i: -scores[i])
        new = hybrid_order(query, facts, scores)
        assert sorted(new) == list(range(len(facts)))
        expected = {i - 1 for i in labels}
        before, after = expected.intersection(old[:5]), expected.intersection(new[:5])
        assert before <= after, query
        baseline_hits += len(before)
        hybrid_hits += len(after)
        if query == "工单 DEV-17":
            assert new[0] == 54
    assert (baseline_hits, hybrid_hits) == (21, 22)


@pytest.mark.parametrize(
    ("query", "wrong", "right"),
    [
        ("DEV-17", "DEV-173", "dev-17"),
        ("Java", "JavaScript", "使用JAVA开发"),
        ("C++", "C语言", "C++开发"),
        ("8.0", "18.0", "MySQL 8.0"),
        ("北极星", "北极熊", "迁移北极星计划"),
    ],
)
def test_exact_terms_break_close_scores(query, wrong, right):
    assert hybrid_order(query, [wrong, right], [0.75, 0.72]) == [1, 0]
    assert hybrid_order(query, [wrong, right], [0.94, 0.1]) == [0, 1]


def test_ties_follow_authorized_recency_and_long_queries_stay_bounded():
    assert hybrid_order("?", ["新", "旧"], [0.5, 0.5]) == [0, 1]
    facts = ["候选"] * 999 + ["北极星"]
    assert hybrid_order("问题" * 3997 + "北极星", facts, [0.4] * 1000)[0] == 999


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
@pytest.mark.parametrize("failure", ["none", "missing", "foreign", "duplicate", "bad", "forgot"])
async def test_pipeline_keeps_pin_rechecks_snapshot_and_falls_back(mode, failure):
    config = settings(
        memory_qdrant_url="http://qdrant",
        memory_profile_url="http://java",
        memory_index_read=True,
        memory_index_ranking=mode,
        agent_session_store="redis",
        agent_session_redis_url="redis://127.0.0.1:6379",
    )
    requests = []

    def respond(request):
        requests.append(request.url.path)
        body = json.loads(request.content)
        if request.url.path.endswith("/embeddings"):
            assert body["input"] == ["DEV-17"]
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})
        ids = body["filter"]["must"][0]["has_id"]
        assert len(ids) == 2
        hits = [{"id": ids[0], "score": 0.75}, {"id": ids[1], "score": 0.72}]
        if failure == "missing":
            hits.pop()
        elif failure == "foreign":
            hits[0]["id"] = "other"
        elif failure == "duplicate":
            hits[0]["id"] = ids[1]
        elif failure == "bad":
            hits[0]["score"] = "nan"
        return httpx.Response(200, json={"result": {"points": hits}})

    class Pool(Profiles):
        async def recall(self, ctx):
            cleared = failure == "forgot" and bool(requests)
            return Profile(
                tenantId="acme",
                userId="alice",
                enabled=True,
                generation=int(cleared),
                facts=[] if cleared else ["固定", "DEV-173", "DEV-17"],
                recordIds=[] if cleared else [3, 2, 1],
                pinnedCount=0 if cleared else 1,
                recallLimit=2,
            )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ranker = MemoryRanker(config, embeddings=client)
        await ranker.qdrant.aclose()
        ranker.qdrant = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            gen = Generator("")
            service = ChatMemoryService(Store(), gen, Pool(), 5, ranker=ranker)
            await service.chat(ChatRequest(chatId="demo", message="DEV-17"), context())
            expected = "DEV-17" if mode == "hybrid" and failure == "none" else "DEV-173"
            assert gen.calls[0]["profile"] == ([] if failure == "forgot" else ["固定", expected])
            assert len(requests) == 2
        finally:
            await ranker.close()


async def test_large_pool_reorders_shuffled_scores_without_crossing_owner_boundary():
    config = settings(
        memory_qdrant_url="http://qdrant",
        memory_profile_url="http://java",
        memory_index_read=True,
        memory_index_ranking="hybrid",
        agent_session_store="redis",
        agent_session_redis_url="redis://127.0.0.1:6379",
    )
    facts = ["背景" * 900 + " DEV-173"] * 999 + ["旧工单 DEV-17"]
    ids = list(range(1, 1001))

    def respond(request):
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})
        keys = json.loads(request.content)["filter"]["must"][0]["has_id"]
        assert len(keys) == 1000
        points = [{"id": key, "score": 0.5} for key in reversed(keys)]
        return httpx.Response(200, json={"result": {"points": points}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ranker = MemoryRanker(config, embeddings=client)
        await ranker.qdrant.aclose()
        ranker.qdrant = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            assert (await ranker.rank("DEV-17", facts, context(), ids))[0] == facts[-1]
        finally:
            await ranker.close()
