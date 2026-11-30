"""Debounced StartIngestionJob.

`process` sends one small SQS message per changed document. This Lambda reads that
queue with a batching window (up to 5 minutes), so a crawl that changes 500 pages
starts one ingestion job instead of 500. A data source runs one ingestion job at a
time: if a job is already running, the batch fails and SQS retries it after the
visibility timeout. Logic for starting the job is adapted from
sample-crawl4ai-bedrock-knowledge-base (crawl4ai_bedrock_kb/ingest.py, MIT-0).
"""

from __future__ import annotations

import logging
from typing import Any

from botocore.exceptions import ClientError

from crawl2rag.handlers import runtime

logger = logging.getLogger(__name__)

_BUSY = ["STARTING", "IN_PROGRESS", "STOPPING"]


class IngestionBusy(RuntimeError):
    pass


def start_ingestion(agent: Any, kb_id: str, ds_id: str) -> str:
    running = agent.list_ingestion_jobs(
        knowledgeBaseId=kb_id,
        dataSourceId=ds_id,
        filters=[{"attribute": "STATUS", "operator": "EQ", "values": _BUSY}],
        maxResults=1,
    ).get("ingestionJobSummaries", [])
    if running:
        raise IngestionBusy(f"ingestion job {running[0]['ingestionJobId']} still {running[0]['status']}")
    try:
        job = agent.start_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=ds_id)["ingestionJob"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("ConflictException", "ServiceQuotaExceededException"):
            raise IngestionBusy(str(exc)) from exc
        raise
    logger.info("started ingestion job %s (%s)", job["ingestionJobId"], job["status"])
    return job["ingestionJobId"]


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    kb_id = runtime.env("KB_ID", "NONE")
    ds_id = runtime.env("DATA_SOURCE_ID", "NONE")
    if kb_id == "NONE" or ds_id == "NONE":
        logger.warning("KB_ID/DATA_SOURCE_ID not set; skipping ingestion for %d message(s)",
                       len(event.get("Records", [])))
        return {"started": None}
    # Raising fails the whole batch, which is what we want: retry after the running job.
    job_id = start_ingestion(runtime.client("bedrock-agent"), kb_id, ds_id)
    return {"started": job_id}
