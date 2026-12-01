"""S3 key layout and document identity.

raw/{site_id}/{slug}.md (+ .metadata.json)                  written by collectors, S3-versioned
kb/{site_id}/{slug}/v0002.md (+ .metadata.json)              ONLY the live version; the KB data source
archive/{site_id}/{slug}/v0001/document.md (+ .metadata.json) superseded and withdrawn versions

kb/ never holds an old version, so a KB consumer that cannot filter on metadata
(for example AWS Quick) still only sees current content. Moving a version out of kb/
deletes it there, and the next incremental sync drops its chunks.

`_base_name` is adapted from sample-crawl4ai-bedrock-knowledge-base
(crawl4ai_bedrock_kb/crawl.py, MIT-0, Copyright Amazon.com, Inc. or its affiliates).
Changed: shorter slug, lowercase, used for S3 keys instead of local files.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit

RAW_PREFIX = "raw/"
KB_PREFIX = "kb/"
ARCHIVE_PREFIX = "archive/"
STATE_PREFIX = "_state/"
METADATA_SUFFIX = ".metadata.json"

_UNSAFE = re.compile(r"[^a-z0-9._-]+")


def canonical_url(url: str) -> str:
    """Lowercase scheme/host, drop default port, fragment and dot segments."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    path = posixpath.normpath("/" + unquote(parts.path or "/").lstrip("/"))
    if parts.path.endswith("/") and path != "/":
        path += "/"
    return urlunsplit((scheme, host, quote(path, safe="/!$&'()*+,;=:@-._~"), parts.query, ""))


def doc_slug(url: str) -> str:
    """Deterministic, filesystem- and S3-safe name for one URL."""
    canonical = canonical_url(url)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    path = unquote(urlsplit(canonical).path).strip("/").lower() or "index"
    slug = _UNSAFE.sub("-", path).strip("-.")[:60] or "index"
    return f"{slug}-{digest}"


def doc_key(site_id: str, url: str) -> str:
    return f"{site_id}/{doc_slug(url)}"


def raw_key(site_id: str, url: str) -> str:
    return f"{RAW_PREFIX}{doc_key(site_id, url)}.md"


def kb_key(key: str, version: int) -> str:
    return f"{KB_PREFIX}{key}/v{version:04d}.md"


def archive_key(key: str, version: int) -> str:
    return f"{ARCHIVE_PREFIX}{key}/v{version:04d}/document.md"


def sidecar_key(md_key: str) -> str:
    return f"{md_key}{METADATA_SUFFIX}"


def doc_key_from_raw(key: str) -> str:
    if not key.startswith(RAW_PREFIX) or not key.endswith(".md"):
        raise ValueError(f"not a raw document key: {key}")
    return key[len(RAW_PREFIX) : -len(".md")]


def site_id_from_raw(key: str) -> str:
    """Site id segment of a raw document key (raw/{site_id}/{slug}.md)."""
    return doc_key_from_raw(key).split("/", 1)[0]


def same_site(url: str, site_url: str) -> bool:
    """True when url is on the site's host or one of its subdomains."""
    host = (urlsplit(url).hostname or "").lower()
    site_host = (urlsplit(site_url).hostname or "").lower()
    return bool(host) and (host == site_host or host.endswith("." + site_host))
