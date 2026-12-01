"""Firecrawl v2 collector (SaaS, or a self-hosted Firecrawl via FIRECRAWL_API_URL).

Verified against docs.firecrawl.dev:
  POST /v2/crawl   https://docs.firecrawl.dev/api-reference/endpoint/crawl-post
     url, includePaths, excludePaths (regex on the URL pathname, RE2 syntax),
     maxDiscoveryDepth, limit, sitemap, crawlEntireDomain, allowSubdomains,
     webhook {url, headers, metadata, events: started|page|completed|failed},
     scrapeOptions {formats, onlyMainContent}
  POST /v2/scrape  same scrape options, synchronous
  formats: {"type": "markdown"}, {"type": "changeTracking"},
           {"type": "json", "schema": {...}, "prompt": "..."}
     https://docs.firecrawl.dev/features/change-tracking
     changeTracking.changeStatus is one of new | same | changed | removed
  Webhooks: https://docs.firecrawl.dev/webhooks/events
     payload {success, type: crawl.started|crawl.page|crawl.completed, id, webhookId,
              data: [page], metadata, error}; a failed page is crawl.page with success=false.
     There is no crawl.failed event; crawl.completed is always success=true.
  Signature: https://docs.firecrawl.dev/webhooks/security
     header X-Firecrawl-Signature: sha256=<hex HMAC-SHA256 of the raw body, keyed by
     the account webhook secret>.

TODO: the signature covers only the body; Firecrawl documents no timestamp, so a
captured request could be replayed. Writes are idempotent (deterministic keys plus
content hashing), so a replay cannot create new versions. If that is not enough,
store `webhookId` with a TTL and reject repeats.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from crawl2rag.collectors.base import Collector, Page, RunContext, SubmitResult
from crawl2rag.config import Site
from crawl2rag.sidecar import extraction_schema

logger = logging.getLogger(__name__)

DEFAULT_API_URL = "https://api.firecrawl.dev"
SIGNATURE_HEADER = "x-firecrawl-signature"
# The CDK stack seeds the secret with this value; it is never a usable credential.
PLACEHOLDER_SECRET = "REPLACE_ME"
MIN_WEBHOOK_SECRET_LENGTH = 16
_DEFAULT_PROMPT = (
    "Extract document metadata for a regulatory or technical knowledge base. "
    "Use only facts stated on the page; leave a field empty when it is not stated. "
    "Dates as YYYY-MM-DD."
)


class FirecrawlError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"Firecrawl HTTP {status}: {message}")
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.status == 429 or self.status >= 500


class FirecrawlClient:
    def __init__(self, api_key: str, api_url: str = DEFAULT_API_URL, timeout: float = 60):
        self.api_key = api_key
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.api_url}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:  # noqa: S310 (fixed https URL)
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise FirecrawlError(exc.code, exc.read().decode("utf-8", "replace")[:500]) from exc

    def crawl(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._post("/v2/crawl", body)

    def scrape(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._post("/v2/scrape", body)


def scrape_formats(metadata_schema: dict[str, Any], extract: bool = True) -> list[dict[str, Any]]:
    """markdown + changeTracking, plus JSON extraction with the configured schema.

    changeTracking requires markdown in the same request (it diffs the Markdown).
    JSON extraction costs extra credits per page; pass extract=False to turn it off.
    """
    formats: list[dict[str, Any]] = [{"type": "markdown"}, {"type": "changeTracking"}]
    if extract and metadata_schema.get("properties"):
        formats.append(
            {
                "type": "json",
                "schema": extraction_schema(metadata_schema),
                "prompt": metadata_schema.get("x-prompt", _DEFAULT_PROMPT),
            }
        )
    return formats


def build_crawl_request(
    site: Site, run: RunContext, webhook_url: str, extract: bool = True
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "url": site.url,
        "maxDiscoveryDepth": run.sites.max_depth(site),
        "limit": run.sites.limit(site),
        "sitemap": "include",
        "crawlEntireDomain": False,
        "allowSubdomains": False,
        "allowExternalLinks": False,
        "webhook": {
            "url": webhook_url,
            "metadata": {"site_id": site.id, "run_id": run.run_id},
            "events": ["started", "page", "completed"],
        },
        "scrapeOptions": {
            "formats": scrape_formats(run.metadata_schema, extract),
            "onlyMainContent": True,
        },
    }
    if site.include_paths:
        body["includePaths"] = site.include_paths
    if site.exclude_paths:
        body["excludePaths"] = site.exclude_paths
    return body


def build_scrape_request(url: str, run: RunContext, extract: bool = True) -> dict[str, Any]:
    return {"url": url, "formats": scrape_formats(run.metadata_schema, extract), "onlyMainContent": True}


def webhook_secret_usable(secret: str | None) -> bool:
    """False for an unset, placeholder or too short secret: such a value must never authenticate.
    Checked after stripping whitespace, so a short secret padded by a copy-paste does not pass.
    """
    value = (secret or "").strip()
    return value != PLACEHOLDER_SECRET and len(value) >= MIN_WEBHOOK_SECRET_LENGTH


def verify_signature(secret: str, raw_body: bytes, header_value: str | None) -> bool:
    """Timing-safe check of X-Firecrawl-Signature (sha256=<hex>) over the raw body.
    Fails closed when the configured secret is not usable (see webhook_secret_usable).
    """
    if not webhook_secret_usable(secret) or not header_value or "=" not in header_value:
        return False
    algorithm, received = header_value.split("=", 1)
    if algorithm.strip().lower() != "sha256":
        return False
    # Sign with the same stripped value that was validated (Firecrawl secrets have no whitespace).
    expected = hmac.new(secret.strip().encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    # Compare bytes: compare_digest raises TypeError on non-ASCII str input.
    return hmac.compare_digest(received.strip().lower().encode("utf-8"), expected.encode("ascii"))


def page_from_document(doc: dict[str, Any]) -> Page | None:
    """Turn one Firecrawl document (scrape result or crawl.page data item) into a Page."""
    meta = doc.get("metadata") or {}
    url = meta.get("url") or meta.get("sourceURL")
    if not url:
        return None
    change = (doc.get("changeTracking") or {}).get("changeStatus")
    status_code = meta.get("statusCode")
    if isinstance(status_code, int) and status_code >= 400 and change != "removed":
        return None
    extracted = doc.get("json") if isinstance(doc.get("json"), dict) else {}
    return Page(
        url=url,
        markdown=doc.get("markdown") or "",
        title=meta.get("title") or "",
        extracted=extracted,
        change_status=change,
    )


@dataclass
class WebhookEvent:
    type: str
    job_id: str
    success: bool
    metadata: dict[str, Any]
    pages: list[Page] = field(default_factory=list)
    error: str | None = None


def parse_webhook(payload: dict[str, Any]) -> WebhookEvent:
    event = WebhookEvent(
        type=str(payload.get("type", "")),
        job_id=str(payload.get("id", "")),
        success=bool(payload.get("success", False)),
        metadata=payload.get("metadata") or {},
        error=payload.get("error"),
    )
    if event.type == "crawl.page" and event.success:
        for doc in payload.get("data") or []:
            page = page_from_document(doc)
            if page:
                event.pages.append(page)
    return event


class FirecrawlCollector(Collector):
    name = "firecrawl"

    def __init__(self, client: FirecrawlClient, writer: Any = None, extract: bool = True):
        self.client = client
        self.writer = writer  # RawWriter, needed only for synchronous single-page scrapes
        self.extract = extract

    def submit(self, site: Site, run: RunContext) -> SubmitResult:
        # A site with max_depth 0 is one page: scrape it directly, no webhook round-trip.
        if run.sites.max_depth(site) == 0 and self.writer is not None:
            pages = list(self.collect(site, run))
            written = sum(1 for p in pages if self.writer.write(site, p, self.name))
            return SubmitResult("collected", pages=written, detail="single-page scrape")
        if not run.webhook_url:
            raise ValueError("webhook_url is required for Firecrawl crawls")
        resp = self.client.crawl(build_crawl_request(site, run, run.webhook_url, self.extract))
        if not resp.get("success"):
            raise FirecrawlError(200, json.dumps(resp)[:500])
        logger.info("submitted crawl %s for %s", resp.get("id"), site.id)
        return SubmitResult("submitted", job_id=resp.get("id"))

    def collect(self, site: Site, run: RunContext):
        resp = self.client.scrape(build_scrape_request(site.url, run, self.extract))
        page = page_from_document(resp.get("data") or {}) if resp.get("success") else None
        return [page] if page else []
