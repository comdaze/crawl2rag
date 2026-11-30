"""Bedrock `<file>.metadata.json` sidecars, driven by a configurable metadata schema.

Sidecar format (Bedrock S3 data source):
  {"metadataAttributes": {"key": {"value": {"type": "STRING", "stringValue": "..."},
                                  "includeForEmbedding": false}}}
  https://docs.aws.amazon.com/bedrock/latest/userguide/kb-metadata.html

The typed-attribute encoding and the size check are adapted from
sample-crawl4ai-bedrock-knowledge-base (crawl4ai_bedrock_kb/crawl.py, MIT-0,
Copyright Amazon.com, Inc. or its affiliates). Changed: types come from the metadata
schema, dates become NUMBER (YYYYMMDD) so they work with range filters, and
`includeForEmbedding` is set per attribute (idea from bedrock-web-kb-brightdata).

Metadata schema: a JSON Schema object whose properties carry two extra keys:
  x-source: "extract"  -> asked from the Firecrawl JSON extractor
            "pipeline" -> filled in by crawl2rag (url, dates, hash, status)
            "both"     -> extracted as a hint, final value set by the pipeline
  x-embed:  true       -> includeForEmbedding (adds the value to the embedded text)
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date, datetime
from typing import Any

MAX_SIDECAR_BYTES = 10 * 1024  # Bedrock limit for one metadata file
_MAX_STRING = 500
_MAX_LIST = 20


def extraction_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """JSON Schema to send to Firecrawl: only extractable fields, x-* keys removed."""
    props = {
        name: {k: copy.deepcopy(v) for k, v in spec.items() if not k.startswith("x-")}
        for name, spec in schema.get("properties", {}).items()
        if spec.get("x-source") in ("extract", "both")
    }
    return {"type": "object", "properties": props}


def to_yyyymmdd(value: Any) -> int | None:
    """Parse a date-ish value into an integer YYYYMMDD, or None."""
    if value is None or value == "":
        return None
    if isinstance(value, int) and 19000101 <= value <= 29991231:
        return value
    if isinstance(value, (date, datetime)):
        return int(value.strftime("%Y%m%d"))
    match = re.match(r"^\s*(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", str(value))
    if not match:
        return None
    year, month, day = (int(g) for g in match.groups())
    try:
        return int(date(year, month, day).strftime("%Y%m%d"))
    except ValueError:
        return None


def _attribute(spec: dict[str, Any], value: Any) -> dict[str, Any] | None:
    kind = spec.get("type", "string")
    if spec.get("format") == "date":
        number = to_yyyymmdd(value)
        return None if number is None else {"type": "NUMBER", "numberValue": number}
    if kind == "array":
        items = [str(v)[:_MAX_STRING] for v in (value or []) if v not in (None, "")]
        return {"type": "STRING_LIST", "stringListValue": items[:_MAX_LIST]} if items else None
    if kind == "boolean":
        return {"type": "BOOLEAN", "booleanValue": bool(value)}
    if kind in ("number", "integer"):
        try:
            return {"type": "NUMBER", "numberValue": float(value) if kind == "number" else int(value)}
        except (TypeError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if "enum" in spec and text not in spec["enum"]:
        return None
    return {"type": "STRING", "stringValue": text[:_MAX_STRING]}


def build_sidecar(attributes: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Encode plain attributes as a Bedrock sidecar.

    Keys in the schema use its types. Keys not in the schema are kept as STRING,
    filter-only, so collectors can add bookkeeping fields (site_id, change_status).
    Empty values are dropped: Bedrock rejects empty lists and they never help filters.
    """
    props = schema.get("properties", {})
    typed: dict[str, Any] = {}
    for key, value in attributes.items():
        if value is None:
            continue
        spec = props.get(key, {"type": _guess_type(value)})
        attribute = _attribute(spec, value)
        if attribute is None:
            continue
        typed[key] = {"value": attribute, "includeForEmbedding": bool(spec.get("x-embed", False))}
    sidecar = {"metadataAttributes": typed}
    size = len(dumps(sidecar).encode("utf-8"))
    if size > MAX_SIDECAR_BYTES:
        raise ValueError(f"metadata sidecar is {size} bytes; maximum is {MAX_SIDECAR_BYTES}")
    return sidecar


def _guess_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, (list, tuple)):
        return "array"
    return "string"


def read_sidecar(sidecar: dict[str, Any]) -> dict[str, Any]:
    """Decode a Bedrock sidecar back into plain attributes."""
    out: dict[str, Any] = {}
    for key, entry in sidecar.get("metadataAttributes", {}).items():
        value = entry.get("value", {})
        for field in ("stringValue", "numberValue", "booleanValue", "stringListValue"):
            if field in value:
                out[key] = value[field]
                break
    return out


def dumps(sidecar: dict[str, Any]) -> str:
    return json.dumps(sidecar, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
