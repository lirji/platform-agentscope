"""退款发起与只读回执共用业务身份。租户和用户由可信上下文提供。"""

from dataclasses import dataclass
from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field


class RefundDispatchRequest(BaseModel):
    """短时签名只授权默认会话的单笔发起。身份来自内部认证上下文。"""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    message: str = Field(min_length=1, max_length=20000, repr=False)
    dedupe_id: str = Field(alias="dedupeId", pattern=r"^agent-refund-[0-9a-f]{64}$")
    expires_at: int = Field(alias="expiresAt")
    proof: str = Field(pattern=r"^v1=[0-9a-f]{64}$", repr=False)


class RefundReceiptRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    chat_id: str | None = Field(default=None, alias="chatId")
    message: str
    dedupe_id: str | None = Field(default=None, alias="dedupeId")
    webhook_url: str | None = Field(default=None, alias="webhookUrl")


@dataclass(frozen=True, slots=True)
class RefundIdentity:
    """退款写入与回执必须使用同一组账本字段。不能根据查询结果切换键空间。"""

    chat_id: str
    dedupe_id: str

    @classmethod
    def from_request(cls, key: str, user_id: str) -> "RefundIdentity":
        # 只有新业务明确选择互通协议时才复用 Java Agent 的默认会话与摘要。
        # 旧请求继续按用户隔离。避免升级后重试创建第二个审批实例。
        if key.startswith("refund-v1:"):
            digest = sha256(key.encode("utf-8")).hexdigest()
            return cls("default", f"agent-refund-{digest}")
        return cls(f"agent:{user_id}", key)
