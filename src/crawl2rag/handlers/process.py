"""S3 ObjectCreated on raw/*.md -> versioned KB document (see crawl2rag.processor)."""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import unquote_plus

from crawl2rag import layout
from crawl2rag.config import Access
from crawl2rag.handlers import runtime
from crawl2rag.processor import Sinks, process_raw
from crawl2rag.versioning import VersionStore

logger = logging.getLogger(__name__)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    s3 = runtime.client("s3")
    changes = os.environ.get("CHANGES_TABLE")
    store = VersionStore(runtime.table(runtime.env("TABLE_NAME")),
                         changes_table=runtime.table(changes) if changes else None)
    sinks = Sinks(runtime.client("sns"), os.environ.get("TOPIC_ARN"),
                  runtime.client("sqs"), os.environ.get("INGEST_QUEUE_URL"))
    outcomes = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = unquote_plus(record["s3"]["object"]["key"])
        if not key.endswith(".md"):
            continue
        site = runtime.sites().get(layout.site_id_from_raw(key))
        if site is None or site.access is Access.LICENSED:
            # Only collectors of this stack write raw/; still, never publish an object whose
            # site is not a public site of the deployed list.
            logger.warning("%s: site not in the site list or licensed, not processed", key)
            outcomes.append({"doc_key": key, "action": "skip", "reason": "site not admitted"})
            continue
        outcome = process_raw(s3, bucket, key, store, runtime.metadata_schema(), sinks)
        logger.info("%s: %s (%s) v%s %s", outcome.doc_key, outcome.action, outcome.reason,
                    outcome.version, outcome.status or "")
        outcomes.append(outcome.__dict__)
    return {"outcomes": outcomes}
