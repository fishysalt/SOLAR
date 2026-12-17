"""轻量文本相似度（无第三方依赖），用于经验/课程检索排序。"""

from __future__ import annotations

import re
from typing import Iterable, List, Set

_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "your", "you", "are",
    "任务", "使用", "请", "的", "了", "并", "把", "在", "中", "一个", "根据",
}


def tokenize(text: str) -> List[str]:
    text = str(text or "").lower()
    words = re.findall(r"[a-z0-9_]{2,}", text)
    zh = re.findall(r"[\u4e00-\u9fff]+", text)
    grams: List[str] = []
    for seg in zh:
        if len(seg) == 1:
            grams.append(seg)
        else:
            grams.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    tokens = [w for w in words if w not in _STOP] + [g for g in grams if g not in _STOP]
    # 去重保持顺序
    seen = set()
    out = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def overlap_score(query_tokens: Iterable[str], doc_tokens: Iterable[str]) -> float:
    q = set(query_tokens)
    d = set(doc_tokens)
    if not q or not d:
        return 0.0
    inter = q & d
    if not inter:
        return 0.0
    # 对较长 token 命中给更高权重，并做长度归一
    raw = sum(min(len(t), 8) for t in inter)
    denom = sum(min(len(t), 8) for t in q)
    return raw / max(1.0, denom)
