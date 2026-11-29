from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.config import get_settings


_TOKEN_RE = re.compile(r"[a-z0-9₹%]+", re.I)


def _tokenize(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(text or "")]


@lru_cache(maxsize=1)
def load_kb() -> list[dict[str, Any]]:
    settings = get_settings()
    path = Path(settings.kb_path)
    if not path.is_absolute():
        # resolve relative to repo root
        path = Path(__file__).resolve().parent.parent / settings.kb_path
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    return []


def _score(query: str, doc: dict[str, Any]) -> float:
    q_tokens = _tokenize(query)
    if not q_tokens:
        return 0.0
    content = f"{doc.get('title','')} {doc.get('content','')}"
    d_tokens = _tokenize(content)
    if not d_tokens:
        return 0.0
    d_freq: dict[str, int] = {}
    for t in d_tokens:
        d_freq[t] = d_freq.get(t, 0) + 1
    # simple TF-IDF-ish score with query term coverage
    score = 0.0
    for qt in set(q_tokens):
        tf = d_freq.get(qt, 0)
        if tf:
            score += (1 + math.log(1 + tf)) * (1.0 + len(qt) / 10)
    # phrase/title boosts
    ql = query.lower()
    if any(w in ql for w in ["fee", "price", "cost", "₹", "17900", "27900"]):
        if doc.get("id") == "fees":
            score += 5
    if any(w in ql for w in ["document", "doc", "index", "noc", "agreement", "possession", "share"]):
        if doc.get("id") == "legal_docs":
            score += 5
    if any(w in ql for w in ["stage", "step", "onboarding", "process"]):
        if doc.get("id") == "onboarding_steps":
            score += 4
    if any(w in ql for w in ["score", "completion", "percent", "missing"]):
        if doc.get("id") == "completion_score":
            score += 4
    if any(w in ql for w in ["upload", "photo", "image", "link", "expire"]):
        if doc.get("id") == "uploads":
            score += 4
    return score


def retrieve(query: str, top_k: int = 3) -> list[dict[str, Any]]:
    kb = load_kb()
    scored = []
    for doc in kb:
        s = _score(query, doc)
        if s > 0:
            scored.append({**doc, "_score": s})
    scored.sort(key=lambda x: x["_score"], reverse=True)
    if not scored:
        # return key defaults for grounding
        defaults = [d for d in kb if d.get("id") in {"fees", "legal_docs", "completion_score"}]
        return defaults[:top_k]
    return scored[:top_k]


def build_grounding_context(query: str, top_k: int = 3) -> str:
    docs = retrieve(query, top_k=top_k)
    if not docs:
        return ""
    lines = ["BEOWNED_KB_GROUNDING (use only these facts; if unknown ask seller or mark unverified):"]
    for d in docs:
        lines.append(f"- [{d.get('id')}] {d.get('title')}: {d.get('content')}")
    lines.append("STRICT RULES: Never hallucinate fees, policies, or property attributes. Never invent fields outside schema. If unknown, ask seller or mark unverified.")
    return "\n".join(lines)
