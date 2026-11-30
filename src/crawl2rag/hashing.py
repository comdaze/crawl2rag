"""Content hashing for change detection and exact-duplicate suppression.

Ported from bedrock-web-kb-brightdata (src/web_kb/s3_loader.py, MIT-0,
Copyright Amazon.com, Inc. or its affiliates). Unchanged logic.
"""

from __future__ import annotations

import hashlib
import re


def content_hash(markdown: str) -> str:
    """SHA-256 of the whitespace-normalized text.

    Normalizing whitespace stops different line breaks from reading as a content
    change and triggering a pointless re-embed.
    """
    normalized = re.sub(r"\s+", " ", markdown).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
