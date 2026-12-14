"""近邻只用于建议。明确否定和互斥属性优先, 不能仅凭余弦相似自动覆盖。"""

import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Field


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=2000)


def _slot(text: str) -> tuple[str, str, bool]:
    value = re.sub(r"[\s。!]+", "", unicodedata.normalize("NFKC", text).casefold())
    if re.search("以前|曾经|过去|打算|计划|可能|如果|也住", value):
        return "historical", value, False
    for slot, pattern in (
        ("home", r"(?:搬到|搬去|居住在|住在|现居|定居在?)(.+)"),
        ("language", r"(?:使用|用|以)(中文|英文|英语|日语|法语)(?:回复|回答|交流)"),
        ("primary", r"(?:主要使用|主力语言是|首选)(.+)"),
        ("like", r"(?:喜欢|偏爱|爱喝|喜爱|偏好)(.+)"),
    ):
        match = re.search(pattern, value)
        if match:
            target = match[1].replace("英语", "英文")
            return slot, target, bool(re.search("不再|不|别|讨厌", value[: match.start()]))
    return "", value, False


def relation(query: str, fact: str, cosine: float) -> str:
    """仅对同一对象或单值槽位标冲突, 其他近邻留给用户判定。"""
    a, x, neg = _slot(query)
    b, y, old = _slot(fact)
    if "historical" in (a, b):
        return "related"
    if a == b:
        if x == y:
            return "conflict" if neg != old else "duplicate"
        if a in {"home", "language", "primary"} and not neg and not old:
            return "conflict"
        if a == "like":
            return "coexist"
    return "similar" if cosine >= 0.84 else "related"
