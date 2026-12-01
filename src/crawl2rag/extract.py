"""LLM metadata extraction with Amazon Bedrock, for collectors without built-in extraction.

Firecrawl extracts metadata with its JSON format. Crawl4AI does not, so this module asks
a Bedrock model for the same fields, using the same metadata schema:

  * only properties with x-source extract/both are requested (sidecar.extraction_schema)
  * the model must answer through a single tool call whose input schema is that JSON
    Schema (Converse toolChoice), so the output is structured
  * the answer is treated as untrusted: unknown keys and pipeline-only keys are dropped,
    strings are trimmed; the sidecar builder enforces types and enums afterwards
  * the lifecycle `status` is never taken from here (pipeline-only); the page's own
    label goes to `doc_status`

Off by default. Enable with EXTRACT_MODEL_ID (for example us.amazon.nova-lite-v1:0)
or `--extract-model` on the Crawl4AI task.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from crawl2rag.sidecar import extraction_schema

logger = logging.getLogger(__name__)

TOOL_NAME = "record_document_metadata"
_DEFAULT_PROMPT = (
    "Extract document metadata. Use only facts stated on the page and leave a field out "
    "when it is not stated. Dates as YYYY-MM-DD."
)
_MAX_INPUT_CHARS = 24_000  # about 6k tokens: metadata sits at the top of a page
_MAX_STRING = 500
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
# Placeholder answers models give instead of leaving a field out.
_EMPTY = {"n/a", "na", "none", "null", "unknown", "not stated", "not specified", "not available", "-"}


def prepare(markdown: str) -> str:
    """Replace images by their alt text: image URLs carry dates (/files/2019-05/x.png)
    that models misread as publication dates."""
    return _IMAGE.sub(lambda m: m.group(1), markdown)[:_MAX_INPUT_CHARS]


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    errors: list[str] = field(default_factory=list)


class BedrockExtractor:
    def __init__(self, client: Any, model_id: str, schema: dict[str, Any], max_tokens: int = 800):
        self.client = client  # boto3 bedrock-runtime client
        self.model_id = model_id
        self.schema = schema
        self.max_tokens = max_tokens  # set explicitly: the default reserves far more quota
        self.json_schema = extraction_schema(schema)
        self.usage = Usage()

    def _request(self, url: str, title: str, markdown: str) -> dict[str, Any]:
        prompt = self.schema.get("x-prompt", _DEFAULT_PROMPT)
        page = prepare(markdown)
        return {
            "modelId": self.model_id,
            "system": [{"text": f"{prompt} Call {TOOL_NAME} exactly once."}],
            "messages": [{"role": "user", "content": [{"text": f"URL: {url}\nTitle: {title}\n\n<page>\n{page}\n</page>"}]}],
            "inferenceConfig": {"maxTokens": self.max_tokens, "temperature": 0},
            "toolConfig": {
                "tools": [{"toolSpec": {"name": TOOL_NAME, "description": "Record the metadata of this document.",
                                        "inputSchema": {"json": self.json_schema}}}],
                "toolChoice": {"tool": {"name": TOOL_NAME}},
            },
        }

    def clean(self, raw: Any) -> dict[str, Any]:
        """Keep only requested fields with plain values; never raise on model output."""
        if not isinstance(raw, dict):
            return {}
        allowed = self.json_schema["properties"]
        out: dict[str, Any] = {}
        for key, value in raw.items():
            if key not in allowed or value in (None, "", []):
                continue
            if isinstance(value, list):
                items = [str(v).strip()[:_MAX_STRING] for v in value if isinstance(v, (str, int, float))]
                items = [v for v in items if v and v.lower() not in _EMPTY][:20]
                if items:
                    out[key] = items
            elif isinstance(value, str):
                text = value.strip()
                if key == "version" and not re.search(r"\d", text):
                    continue  # a revision label has a number (R2, Rev. 1); "Final Guidance" is a status
                if text and text.lower() not in _EMPTY:
                    out[key] = text[:_MAX_STRING]
            elif isinstance(value, (int, float, bool)):
                out[key] = value
        return out

    def extract(self, url: str, title: str, markdown: str) -> dict[str, Any]:
        """Extracted metadata, or {} if the call fails (collection must not stop)."""
        try:
            resp = self.client.converse(**self._request(url, title, markdown))
        except Exception as exc:  # noqa: BLE001 - metadata is best effort
            self.usage.errors.append(f"{url}: {type(exc).__name__}")
            logger.warning("metadata extraction failed for %s: %s", url, exc)
            return {}
        self.usage.calls += 1
        self.usage.input_tokens += resp.get("usage", {}).get("inputTokens", 0)
        self.usage.output_tokens += resp.get("usage", {}).get("outputTokens", 0)
        blocks = resp.get("output", {}).get("message", {}).get("content", [])
        tool_input = next((b["toolUse"].get("input") for b in blocks if "toolUse" in b), None)
        return self.clean(tool_input)


def from_env(schema: dict[str, Any], model_id: str | None) -> BedrockExtractor | None:
    if not model_id:
        return None
    import boto3
    from botocore.config import Config

    client = boto3.client("bedrock-runtime", config=Config(retries={"max_attempts": 5, "mode": "adaptive"}))
    return BedrockExtractor(client, model_id, schema)
