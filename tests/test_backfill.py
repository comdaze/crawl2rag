from crawl2rag.backfill import NOT_RECORDED, backfill
from crawl2rag.collectors.base import Page
from crawl2rag.processor import process_raw
from crawl2rag.reconcile import reconcile
from crawl2rag.storage import RawWriter
from crawl2rag.versioning import VersionStore
from tests.conftest import BUCKET

FIELDS = ("created_at", "status_changed_at", "reason", "retire_reason", "title", "collector")


def test_backfill_restores_fields_and_change_log(aws, schema, sites):
    store = VersionStore(aws["table"])  # like the old code: no change log
    writer = RawWriter(aws["s3"], BUCKET, schema)
    site = sites.get("example-news")
    for text in ("# N\n\nv1", "# N\n\nv2"):
        key = writer.write(site, Page(url=f"{site.url}a", markdown=text, title="N"), "test")
        doc = process_raw(aws["s3"], BUCKET, key, store, schema).doc_key
    reconcile(sites.model_copy(update={"sites": [s for s in sites.sites if s.id != site.id]}),
              store, aws["s3"], BUCKET, apply=True)
    for v in (1, 2):  # strip what the old code never wrote
        aws["table"].update_item(Key={"doc_key": doc, "version": v},
                                 UpdateExpression="REMOVE " + ", ".join(FIELDS))

    full = VersionStore(aws["table"], changes_table=aws["changes"])
    report = backfill(full, aws["s3"], BUCKET)
    assert len(report.versions_updated) == 2 and report.events_written == 3
    assert full.history(doc)[0].created_at is None  # report only

    backfill(full, aws["s3"], BUCKET, apply=True)
    v1, v2 = sorted(full.history(doc), key=lambda r: r.version)
    assert (v1.reason, v1.retire_reason, v1.title) == ("first version", "content changed", "N")
    assert (v2.reason, v2.retire_reason, v2.collector) == ("content changed", NOT_RECORDED, "test")
    assert v1.created_at <= v1.status_changed_at <= v2.status_changed_at
    events = sorted((i["event"], int(i["version"])) for i in aws["changes"].scan()["Items"])
    assert events == [("created", 1), ("updated", 2), ("withdrawn", 2)]

    again = backfill(full, aws["s3"], BUCKET, apply=True)
    assert again.versions_updated == [] and (again.events_written, again.events_present) == (0, 3)
