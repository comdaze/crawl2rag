#!/usr/bin/env python3
"""Local end-to-end dry run with a fake collector and in-memory AWS (moto). No AWS account needed.

    python scripts/dry_run.py [config/sites.example.yaml] [config/metadata_schema.example.json]

Round 1: every routable site gets two fake pages -> v1 current.
Round 2: page 0 of each site changes -> v2 current in kb/, v1 superseded and moved to archive/;
         page 1 unchanged -> skipped.
Round 3: the first site is dropped from the list -> reconcile withdraws its documents (kb/ -> archive/).
kb/ ends with exactly one live version per document.
"""

import sys
from datetime import date
from collections import Counter

from _common import ROOT

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

from crawl2rag import layout  # noqa: E402
from crawl2rag.collectors.base import RunContext  # noqa: E402
from crawl2rag.collectors.fake import FakeCollector  # noqa: E402
from crawl2rag.config import load_metadata_schema, load_sites  # noqa: E402
from crawl2rag.handlers.scheduler import due_messages  # noqa: E402
from crawl2rag.processor import Sinks, process_raw  # noqa: E402
from crawl2rag.reconcile import reconcile  # noqa: E402
from crawl2rag.storage import RawWriter  # noqa: E402
from crawl2rag.versioning import CHANGES_TABLE_DEFINITION, TABLE_DEFINITION, VersionStore  # noqa: E402

BUCKET = "my-bucket"
REGION = "us-east-1"


def run_round(label, sites, schema, s3, store, sinks, revision):
    writer = RawWriter(s3, BUCKET, schema)
    collector = FakeCollector(writer, revision=revision)
    run = RunContext(f"dry-{revision}", sites, schema)
    keys = []


    for msg in due_messages(sites, date.today(), run.run_id, force=True):
        site = sites.get(msg["site_id"])
        keys += [k for k in (writer.write(site, p, "fake", run.run_id) for p in collector.collect(site, run)) if k]
    # In AWS, each raw .md PUT fires an S3 event into the process Lambda.
    outcomes = [process_raw(s3, BUCKET, k, store, schema, sinks) for k in keys]
    print(f"\n== {label}: {len(keys)} raw page(s)")
    for o in outcomes:
        print(f"  {o.action:8} {o.doc_key:55} v{o.version or '-'} {o.status or ''} ({o.reason})")
    return outcomes


def main() -> None:
    sites_path = sys.argv[1] if len(sys.argv) > 1 else ROOT / "config/sites.example.yaml"
    schema_path = sys.argv[2] if len(sys.argv) > 2 else ROOT / "config/metadata_schema.example.json"
    sites, schema = load_sites(sites_path), load_metadata_schema(schema_path)

    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        ddb = boto3.resource("dynamodb", region_name=REGION)
        table = ddb.create_table(TableName="versions", **TABLE_DEFINITION)
        changes = ddb.create_table(TableName="changes", **CHANGES_TABLE_DEFINITION)
        store = VersionStore(table, changes_table=changes)
        sns = boto3.client("sns", region_name=REGION)
        topic = sns.create_topic(Name="changes")["TopicArn"]
        sqs = boto3.client("sqs", region_name=REGION)
        queue = sqs.create_queue(QueueName="ingest")["QueueUrl"]
        sinks = Sinks(sns, topic, sqs, queue)

        run_round("round 1 (first crawl)", sites, schema, s3, store, sinks, revision=1)
        run_round("round 2 (page 0 changed)", sites, schema, s3, store, sinks, revision=2)

        dropped = sites.sites[0].id
        remaining = sites.model_copy(update={"sites": sites.sites[1:]})
        report = reconcile(remaining, store, s3, BUCKET, apply=True, sinks=sinks)
        print(f"\n== round 3: removed site '{dropped}' -> withdrawn {len(report.withdrawn)} document(s)")

        statuses = Counter(i["status"] for i in table.scan()["Items"])
        print(f"\nversions table: {dict(statuses)}")
        events = Counter(i["event"] for i in changes.scan()["Items"])
        print(f"change log: {dict(events)}")
        kb_keys = sorted(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET, Prefix=layout.KB_PREFIX)["Contents"])
        archive = s3.list_objects_v2(Bucket=BUCKET, Prefix=layout.ARCHIVE_PREFIX).get("KeyCount", 0)
        live = statuses.get("current", 0) + statuses.get("draft", 0)
        assert len(kb_keys) == 2 * live, "kb/ must hold exactly one version per live document"
        sample = next(k for k in kb_keys if k.endswith(".metadata.json"))
        print(f"kb/ objects: {len(kb_keys)} (= {live} live docs x md+sidecar); archive/ objects: {archive}")
        print(f"sample sidecar {sample}:")
        print("  " + s3.get_object(Bucket=BUCKET, Key=sample)["Body"].read().decode()[:600])
        pending = int(sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=["ApproximateNumberOfMessages"])
                      ["Attributes"]["ApproximateNumberOfMessages"])
        print(f"ingest queue: {pending} message(s) -> collapsed into one StartIngestionJob per batch window")


if __name__ == "__main__":
    main()
