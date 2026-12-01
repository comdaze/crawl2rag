"""Write collected pages to the raw prefix of the S3 bucket."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from botocore.exceptions import ClientError

from crawl2rag import layout, sidecar
from crawl2rag.collectors.base import Page
from crawl2rag.config import Access, Site

logger = logging.getLogger(__name__)


def raw_attributes(
    site: Site, page: Page, schema: dict[str, Any], collector: str, job_id: str | None, crawl_date: int
) -> dict[str, Any]:
    """Plain attributes for a raw sidecar. Later sources win: extracted < site < pipeline.
    The site list's static_metadata is curated, so it overrides what the LLM extracted:
    one site keeps one spelling of a value (agency: FDA) and filters on it stay exact.
    """
    known = set(schema.get("properties", {}))
    pipeline_only = {k for k, spec in schema.get("properties", {}).items() if spec.get("x-source") == "pipeline"}
    attrs: dict[str, Any] = {k: v for k, v in page.extracted.items()
                             if k in known and k not in pipeline_only and v not in (None, "", [])}
    attrs.update(site.static_metadata)
    attrs.update(
        {
            "title": page.extracted.get("title") or page.title or page.url,
            "source_url": page.url,
            "crawl_date": crawl_date,
            "access": site.access.value,
            "site_id": site.id,
            "category": site.category,
            "priority": site.priority.value,
            "region_group": site.region_group.value,
            "collector": collector,
            "change_status": page.change_status,
            "job_id": job_id,
        }
    )
    return attrs


class RawWriter:
    def __init__(self, s3: Any, bucket: str, schema: dict[str, Any]):
        self.s3 = s3
        self.bucket = bucket
        self.schema = schema

    def write(self, site: Site, page: Page, collector: str, job_id: str | None = None) -> str | None:
        """Write sidecar then Markdown. Returns the Markdown key, or None if skipped.

        The Markdown object is the commit point: the S3 event that starts `process`
        fires on it, and by then its sidecar already exists.
        """
        if site.access is Access.LICENSED:
            # route() never schedules licensed sites; refuse here too, for every write path
            # (webhook, Crawl4AI CLI, single-page scrape).
            logger.warning("licensed site %s: page %s not written", site.id, page.url)
            return None
        if not layout.same_site(page.url, site.url):
            logger.warning("out-of-scope page %s for site %s, skipped", page.url, site.id)
            return None
        key = layout.raw_key(site.id, page.url)
        # Firecrawl change tracking is per Firecrawl team, not per bucket: "same" only
        # means Firecrawl saw it before. Skip it only if we already stored the page.
        if page.change_status == "same" and self._exists(key):
            logger.info("unchanged per change tracking: %s", page.url)
            return None
        if page.change_status != "removed" and not page.markdown.strip():
            logger.warning("empty Markdown for %s, skipped", page.url)
            return None

        crawl_date = int(datetime.now(timezone.utc).strftime("%Y%m%d"))
        attrs = raw_attributes(site, page, self.schema, collector, job_id, crawl_date)
        body = sidecar.dumps(sidecar.build_sidecar(attrs, self.schema))
        self.s3.put_object(
            Bucket=self.bucket,
            Key=layout.sidecar_key(key),
            Body=body.encode("utf-8"),
            ContentType="application/json",
        )
        self.s3.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=page.markdown.encode("utf-8"),
            ContentType="text/markdown; charset=utf-8",
        )
        return key

    def _exists(self, key: str) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
