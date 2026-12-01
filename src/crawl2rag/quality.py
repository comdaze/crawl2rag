"""Markdown quality metrics for comparing collectors on the same page.

All functions are pure so they can be unit-tested and reused (scripts/compare_collectors.py).
"""

from __future__ import annotations

import re
from typing import Any

from crawl2rag.sidecar import to_yyyymmdd

_LINK = r"!?\[[^\]]*\]\([^)]*\)"
_LINK_ONLY = re.compile(rf"^\s*(?:[-*+]|\d+\.)?\s*(?:{_LINK}\s*)+$")
_BOILERPLATE = re.compile(
    r"skip to|cookie|privacy (statement|policy)|accept\s*reject|manage preferences|was this page helpful"
    r"|^\s*#*\s*(success|error)\s*$|alert message|thank you\. your feedback|submit comments"
    r"|follow us|subscribe|back to top|^\s*(?:[-*+]|\d+\.)\s*\[(home|menu|search|contact|login|sign in)\]",
    re.IGNORECASE,
)


def _lines(md: str) -> list[str]:
    return [line for line in md.splitlines() if line.strip()]


def noise(md: str) -> dict[str, Any]:
    lines = _lines(md)
    link_only = sum(1 for line in lines if _LINK_ONLY.match(line))
    return {
        "chars": len(md),
        "lines": len(lines),
        "boilerplate_lines": sum(1 for line in lines if _BOILERPLATE.search(line)),
        "link_only_pct": round(100 * link_only / len(lines), 1) if lines else 0.0,
    }


def structure(md: str) -> dict[str, int]:
    lines = md.splitlines()
    tables = sum(
        1 for i in range(1, len(lines))
        if re.match(r"^\s*\|?\s*:?-{3,}", lines[i]) and lines[i - 1].strip().startswith("|")
    )
    return {
        "headings": sum(1 for line in lines if re.match(r"^\s{0,3}#{1,6}\s+\S", line)),
        "list_items": sum(1 for line in lines if re.match(r"^\s*(?:[-*+]|\d+\.)\s+\S", line)),
        "tables": tables,
    }


def _norm(text: str) -> str:
    text = text.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)  # keep link text, drop URLs
    text = re.sub(r"[*_`#>]", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def completeness(md: str, sentences: list[str]) -> dict[str, Any]:
    body = _norm(md)
    found = [s for s in sentences if _norm(s) in body]
    return {"found": len(found), "total": len(sentences), "missing": [s for s in sentences if s not in found]}


def _simple(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def field_match(field: str, value: Any, truth: Any) -> bool:
    """Does an extracted value agree with the hand-checked truth? truth None = not stated."""
    missing = value in (None, "", [])
    if truth is None:
        return missing
    if missing:
        return False
    if field == "agency":
        aliases = truth if isinstance(truth, list) else [truth]
        return any(_simple(a) == _simple(value) or _simple(a) in _simple(value) for a in aliases)
    if field == "title":
        return _simple(truth) in _simple(value) or _simple(value) == _simple(truth)
    if field == "publish_date":
        number = to_yyyymmdd(value) if not isinstance(value, (int, float)) else int(value)
        return number is not None and str(number).startswith(str(truth).replace("-", ""))
    if field == "topics":
        joined = " | ".join(_simple(v) for v in (value if isinstance(value, list) else [value]))
        return sum(1 for t in truth if _simple(t) in joined) >= 2
    return _simple(value) == _simple(truth)


FIELDS = ("agency", "title", "doc_number", "version", "publish_date", "doc_status", "topics")


def metadata_score(extracted: dict[str, Any], truth: dict[str, Any]) -> dict[str, Any]:
    per_field = {f: field_match(f, extracted.get(f), truth.get(f)) for f in FIELDS}
    return {"fields": per_field, "matched": sum(per_field.values()), "total": len(FIELDS)}
