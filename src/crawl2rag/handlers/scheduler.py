"""EventBridge Scheduler -> one SQS message per due site.

Event (all optional):
  {"site_ids": ["fda-guidance"], "force": true, "date": "2026-01-05"}
  site_ids  restrict to these sites; force ignores the schedule (manual backfill);
  date      evaluate schedules as of this date (testing).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime, timezone
from typing import Any

from crawl2rag.config import SiteList, is_due
from crawl2rag.handlers import runtime
from crawl2rag.routing import route

logger = logging.getLogger(__name__)


def due_messages(sites: SiteList, today: date, run_id: str, site_ids: list[str] | None = None,
                 force: bool = False) -> list[dict[str, Any]]:
    messages = []
    for site in sites.sites:
        if site_ids and site.id not in site_ids:
            continue
        decision = route(site)
        if decision.skipped:
            logger.info("skip %s: %s", site.id, decision.reason)
            continue
        if not force and not is_due(site.id, sites.schedule(site), today):
            continue
        messages.append({"site_id": site.id, "collector": decision.collector.value, "run_id": run_id})
    return messages


def send(sqs: Any, queue_url: str, messages: list[dict[str, Any]]) -> None:
    for start in range(0, len(messages), 10):  # SendMessageBatch takes at most 10
        chunk = messages[start : start + 10]
        resp = sqs.send_message_batch(
            QueueUrl=queue_url,
            Entries=[{"Id": str(i), "MessageBody": json.dumps(m)} for i, m in enumerate(chunk)],
        )
        if resp.get("Failed"):
            raise RuntimeError(f"SendMessageBatch failed: {resp['Failed']}")


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    event = event or {}
    today = date.fromisoformat(event["date"]) if event.get("date") else datetime.now(timezone.utc).date()
    run_id = f"{today:%Y%m%d}-{uuid.uuid4().hex[:8]}"
    messages = due_messages(runtime.sites(), today, run_id, event.get("site_ids"), bool(event.get("force")))
    send(runtime.client("sqs"), runtime.env("SITE_QUEUE_URL"), messages)
    logger.info("run %s: queued %d site(s)", run_id, len(messages))
    return {"run_id": run_id, "queued": [m["site_id"] for m in messages]}
