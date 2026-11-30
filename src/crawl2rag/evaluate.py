"""Golden-set retrieval evaluation: hit@k and MRR.

Ported from bedrock-web-kb-brightdata (src/web_kb/evaluate.py, MIT-0,
Copyright Amazon.com, Inc. or its affiliates). Changed: the retrieve function is
injected (testable without AWS), each question may carry its own Bedrock metadata
filter, and `current_only` adds `status = current` to every query.

Golden set format (eval/golden.example.json):
  [{"question": "...", "expect": ["https://example.com/page"], "filter": {...optional}}]
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CURRENT_ONLY = {"equals": {"key": "status", "value": "current"}}


@dataclass
class QuestionResult:
    question: str
    expect: list[str]
    hit_rank: int | None
    retrieved: list[str]
    top_score: float | None = None

    @property
    def hit(self) -> bool:
        return self.hit_rank is not None


@dataclass
class EvalReport:
    results: list[QuestionResult]
    k: int

    @property
    def hit_rate(self) -> float:
        return sum(r.hit for r in self.results) / len(self.results) if self.results else 0.0

    @property
    def mrr(self) -> float:
        if not self.results:
            return 0.0
        return sum(1.0 / r.hit_rank if r.hit_rank else 0.0 for r in self.results) / len(self.results)

    def render(self) -> str:
        lines = [f"questions: {len(self.results)}   k={self.k}", f"hit@{self.k}: {self.hit_rate:.0%}",
                 f"MRR:     {self.mrr:.2f}"]
        misses = [r for r in self.results if not r.hit]
        if misses:
            lines.append(f"\nmissed ({len(misses)}):")
            for r in misses:
                lines += [f"  - {r.question}", f"      expected: {', '.join(r.expect)}",
                          f"      got:      {', '.join(r.retrieved[:3]) or '(nothing)'}"]
        return "\n".join(lines)


def load_golden(path: str | Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list) or not all("question" in i and "expect" in i for i in data):
        raise ValueError("golden set must be a JSON list of {question, expect[, filter]} objects")
    return data


def _normalize(url: str) -> str:
    return url.rstrip("/").split("?")[0].lower()


def combine_filters(*filters: dict[str, Any] | None) -> dict[str, Any] | None:
    present = [f for f in filters if f]
    if not present:
        return None
    return present[0] if len(present) == 1 else {"andAll": present}


def evaluate(golden: list[dict[str, Any]], retrieve: Callable[[str, int, dict | None], list[dict]],
             k: int = 5, current_only: bool = False) -> EvalReport:
    """`retrieve(question, k, filter)` returns Bedrock Retrieve results (retrievalResults)."""
    results = []
    for item in golden:
        expect = [_normalize(u) for u in item["expect"]]
        flt = combine_filters(CURRENT_ONLY if current_only else None, item.get("filter"))
        chunks = retrieve(item["question"], k, flt)
        got = [_normalize(str(c.get("metadata", {}).get("source_url", ""))) for c in chunks]
        hit_rank = next((i + 1 for i, u in enumerate(got) if u and u in expect), None)
        top = max((c.get("score", 0.0) for c in chunks), default=None)
        results.append(QuestionResult(item["question"], item["expect"], hit_rank, got, top))
    return EvalReport(results, k)


def search_config_key(managed: bool) -> str:
    """Managed KBs reject vectorSearchConfiguration; they take managedSearchConfiguration."""
    return "managedSearchConfiguration" if managed else "vectorSearchConfiguration"


def bedrock_retriever(kb_id: str, client: Any, managed: bool = True) -> Callable[[str, int, dict | None], list[dict]]:
    def retrieve(question: str, k: int, flt: dict | None) -> list[dict]:
        config: dict[str, Any] = {"numberOfResults": k}
        if flt:
            config["filter"] = flt
        resp = client.retrieve(knowledgeBaseId=kb_id, retrievalQuery={"text": question},
                               retrievalConfiguration={search_config_key(managed): config})
        return resp["retrievalResults"]

    return retrieve
