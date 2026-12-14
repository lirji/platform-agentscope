"""使用同一轮合成输入对照旧单条协议和多条候选协议。"""

import json

import httpx
import pytest

from agentscope_platform.application.chat_memory import ChatMemoryService, ChatRequest
from agentscope_platform.infrastructure.http.platform_client import PlatformClient
from test_api import settings
from test_memory_extensions import Generator, Store
from test_runner import context

FACTS = [
    {"text": "我是后端工程师", "type": "work", "confidence": 93},
    {"text": "我喜欢 Java", "type": "technology", "confidence": 87},
    {"text": "我希望用中文回答", "type": "communication", "confidence": 82},
]
MESSAGE = "\uff0c".join(row["text"] for row in FACTS)


async def chat(raw, *, message=MESSAGE, multi=True, status=200, preference=None):
    writes = []

    def send(request):
        assert request.headers["X-Internal-Token"] == context().internal_token
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "tenantId": "acme",
                    "userId": "alice",
                    "facts": [],
                    "enabled": True,
                    "generation": 7,
                },
            )
        writes.append((request.url.path, json.loads(request.content)))
        return httpx.Response(status, json={"pending": True})

    profiles = PlatformClient(
        settings(memory_profile_url="http://java"), transport=httpx.MockTransport(send)
    )
    generator = Generator(raw)
    service = ChatMemoryService(
        Store(), generator, profiles, 5, auto_extract=True, multi_extract=multi
    )
    try:
        result = await service.chat(
            ChatRequest(chatId="demo", message=message, preference=preference), context()
        )
        assert result.reply == "reply"
        return result.preference_status, writes, generator.calls
    finally:
        await profiles.close()


async def test_old_and_new_wire_shapes_and_manual_precedence():
    status, writes, calls = await chat(json.dumps({"facts": FACTS}))
    assert status == "pending" and len(calls) == 2
    assert writes == [
        ("/internal/agent-memory/batch", {"chatId": "demo", "generation": 7, "facts": FACTS})
    ]
    for manual in [True, False]:
        status, writes, calls = await chat(
            '{"fact":"我是后端工程师"}',
            multi=manual,
            preference="我是后端工程师" if manual else None,
        )
        assert len(calls) == (1 if manual else 2)
        assert writes == [
            (
                "/internal/agent-memory",
                {"chatId": "demo", "generation": 7, "text": "我是后端工程师"},
            )
        ]


@pytest.mark.parametrize(
    "text",
    [
        "密码是123",
        "邮箱 a@example.com",
        "身份证号 12345678",
        "不要记住我喜欢 Java",
        "如果我喜欢 Java",
        "这次用英文解释",
        "我不喜欢 Java",
    ],
)
async def test_unsupported_and_sensitive_messages_cannot_be_clipped_into_preferences(text):
    raw = json.dumps({"facts": [dict(FACTS[1], text="喜欢 Java" if "Java" in text else text)]})
    status, writes, calls = await chat(raw, message=text)
    assert status == "none" and not writes
    if "密码" in text or "邮箱" in text or "身份证" in text:
        assert len(calls) == 1


@pytest.mark.parametrize(
    "raw",
    [
        "bad",
        "null",
        json.dumps({"facts": FACTS * 2}),
        json.dumps({"facts": [{"text": "我是后端工程师", "type": "admin", "confidence": 100}]}),
        json.dumps({"facts": [dict(FACTS[0], confidence=True)]}),
        json.dumps({"facts": [dict(FACTS[0], confidence=101)]}),
    ],
)
async def test_invalid_model_payload_preserves_reply(raw):
    status, writes, _ = await chat(raw)
    assert status == "none" and not writes


async def test_removes_duplicates_hallucinations_and_keeps_negation():
    message = "我不喜欢咖啡\uff0c今天临时用英文\uff0c我喜欢 Java"
    negative = dict(FACTS[1], text="我不喜欢咖啡", type="habit")
    rows = [negative, dict(negative, text="今天临时用英文"), FACTS[1], FACTS[1], FACTS[0]]
    status, writes, _ = await chat(json.dumps({"facts": rows}), message=message)
    assert status == "pending" and writes[0][1]["facts"] == [negative, FACTS[1]]


async def test_unknown_write_is_not_replayed():
    status, writes, _ = await chat(json.dumps({"facts": FACTS}), status=503)
    assert status == "unknown" and len(writes) == 1
