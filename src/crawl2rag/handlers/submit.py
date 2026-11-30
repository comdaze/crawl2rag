"""SQS -> submit one collection job per site.

Never waits for a crawl: Firecrawl reports pages to the webhook Lambda, and Crawl4AI
runs as a Fargate task. Failed records are retried by SQS and land in the DLQ after
maxReceiveCount (partial batch responses, so one bad site does not retry the others).
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from crawl2rag.collectors.api import ApiCollector
from crawl2rag.collectors.base import Collector, RunContext
from crawl2rag.collectors.crawl4ai import Crawl4AICollector
from crawl2rag.collectors.firecrawl import DEFAULT_API_URL, FirecrawlClient, FirecrawlCollector
from crawl2rag.config import CollectorType
from crawl2rag.handlers import runtime
from crawl2rag.routing import route
from crawl2rag.storage import RawWriter

logger = logging.getLogger(__name__)


def make_collector(kind: CollectorType) -> Collector:
    if kind is CollectorType.FIRECRAWL:
        client = FirecrawlClient(runtime.firecrawl_secret()["api_key"], os.environ.get("FIRECRAWL_API_URL", DEFAULT_API_URL))
        writer = RawWriter(runtime.client("s3"), runtime.env("BUCKET_NAME"), runtime.metadata_schema())
        return FirecrawlCollector(client, writer, extract=os.environ.get("FIRECRAWL_EXTRACT", "true") == "true")
    if kind is CollectorType.CRAWL4AI:
        return Crawl4AICollector.from_env(runtime.client("ecs"))
    return ApiCollector()


def handler(event: dict[str, Any], context: Any, collector_factory=make_collector) -> dict[str, Any]:
    sites = runtime.sites()
    failures = []
    for record in event.get("Records", []):
        try:
            msg = json.loads(record["body"])
            site = sites.get(msg["site_id"])
            if site is None:
                logger.error("unknown site %s, dropped", msg.get("site_id"))
                continue
            decision = route(site)
            if decision.skipped:
                logger.info("skip %s: %s", site.id, decision.reason)
                continue
            run = RunContext(msg.get("run_id", "manual"), sites, runtime.metadata_schema(),
                             os.environ.get("WEBHOOK_URL"))
            result = collector_factory(decision.collector).submit(site, run)
            logger.info("%s via %s: %s %s %s", site.id, decision.collector, result.status,
                        result.job_id or "", result.detail)
        except Exception:  # noqa: BLE001 - report the record, let SQS retry it
            logger.exception("submit failed for message %s", record.get("messageId"))
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
