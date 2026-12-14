"""混合排序只返回授权快照内的下标。调用方在排序前单独保留置顶项。"""

import math
import re
import unicodedata
from collections import Counter

_TECH = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:\+\+|#)?")
_HAN = re.compile(r"[\u3400-\u9fff]+")


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _coverage(query: str, facts: list[str]) -> list[float]:
    """中文用相邻双字, 编号和技术名按完整词匹配。限制长问题的词数并保留首尾。"""
    text = _normalize(query)
    tokens = dict.fromkeys(_TECH.findall(text))
    pairs = dict.fromkeys(
        word[i : i + 2] for word in _HAN.findall(text) for i in range(len(word) - 1)
    )
    technical = set(list(tokens)[:8] + list(tokens)[-8:])
    chinese = set(list(pairs)[:12] + list(pairs)[-12:])
    if not technical and not chinese:
        return [0.0] * len(facts)
    matches: list[set[str]] = []
    frequency: Counter[str] = Counter()
    for fact in facts:
        normalized = _normalize(fact)
        terms = {pair for pair in chinese if pair in normalized}
        if technical:
            terms.update(technical.intersection(_TECH.findall(normalized)))
        frequency.update(terms)
        matches.append(terms)
    # 同一条里重复出现的词只计一次。越常见的词区分度越低。
    weights = {term: math.log((len(facts) + 1) / count) for term, count in frequency.items()}
    total = math.fsum(weights.values()) or 1.0
    return [math.fsum(weights[t] for t in terms) / total for terms in matches]


def hybrid_order(query: str, facts: list[str], cosine: list[float]) -> list[int]:
    """按 Java 返回的新近顺序对齐余弦值。缺少的业务信号不参与评分。"""
    if len(facts) != len(cosine):
        raise ValueError("misaligned memory scores")
    coverage = _coverage(query, facts)
    # 记录号只能代表先后。倒数排名限制新近加分上限为 0.75, 避免掩盖精确编号。
    scores = [40 * score + 10 * coverage[i] + 15 / (20 + i) for i, score in enumerate(cosine)]
    return sorted(range(len(facts)), key=lambda i: -scores[i])
