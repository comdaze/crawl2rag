#!/usr/bin/env python3
"""Start a KB ingestion job now and wait for it (local use; the Lambda never waits).

    python scripts/sync.py [--no-wait]

Exits 1 if the job fails or any document fails to index: a job can report COMPLETE
while documents failed. Adapted from bedrock-web-kb-brightdata scripts/3_sync.py and
sample-crawl4ai-bedrock-knowledge-base ingest.py (both MIT-0).
"""

import argparse
import sys
import time

from _common import load_env, need

load_env()

import boto3  # noqa: E402

from crawl2rag.handlers.ingest import IngestionBusy, start_ingestion  # noqa: E402

_TERMINAL = {"COMPLETE", "FAILED", "STOPPED"}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--no-wait", action="store_true")
    p.add_argument("--timeout", type=int, default=3600, help="seconds")
    args = p.parse_args()

    kb_id, ds_id = need("KB_ID"), need("DATA_SOURCE_ID")
    agent = boto3.client("bedrock-agent")
    try:
        job_id = start_ingestion(agent, kb_id, ds_id)
    except IngestionBusy as exc:
        sys.exit(f"busy: {exc}")
    print(f"started ingestion job {job_id}")
    if args.no_wait:
        return

    deadline = time.monotonic() + args.timeout
    while True:
        job = agent.get_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=ds_id, ingestionJobId=job_id)["ingestionJob"]
        if job["status"] in _TERMINAL or time.monotonic() > deadline:
            break
        time.sleep(30)
    stats = job.get("statistics", {})
    print(f"status: {job['status']}  scanned={stats.get('numberOfDocumentsScanned')} "
          f"new={stats.get('numberOfNewDocumentsIndexed')} modified={stats.get('numberOfModifiedDocumentsIndexed')} "
          f"deleted={stats.get('numberOfDocumentsDeleted')} failed={stats.get('numberOfDocumentsFailed')}")
    if job["status"] != "COMPLETE" or stats.get("numberOfDocumentsFailed"):
        print("failureReasons:", job.get("failureReasons"))
        sys.exit(1)


if __name__ == "__main__":
    main()
