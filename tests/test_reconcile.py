import json
import pytest

from crawl2rag import layout
from crawl2rag.collectors.base import Page
from crawl2rag.processor import process_raw
from crawl2rag import sidecar
from crawl2rag.reconcile import apply_static_metadata, reconcile
from crawl2rag.storage import RawWriter
from crawl2rag.versioning import Status
from tests.conftest import BUCKET


@pytest.fixture
def loaded(aws, schema, sites):
    writer = RawWriter(aws["s3"], BUCKET, schema)
    for site_id in ("example-docs", "example-news"):
        site = sites.get(site_id)
        key = writer.write(site, Page(url=f"{site.url}a", markdown=f"# {site_id}"), "test")
        process_raw(aws["s3"], BUCKET, key, aws["store"], schema)
    return aws


def _without(sites, site_id):
    return sites.model_copy(update={"sites": [s for s in sites.sites if s.id != site_id]})


def test_report_only_changes_nothing(loaded, sites):
    report = reconcile(_without(sites, "example-news"), loaded["store"], loaded["s3"], BUCKET)
    assert [r.doc_key.split("/")[0] for r in report.orphans] == ["example-news"]
    assert report.withdrawn == []
    assert all(r.status is Status.CURRENT for r in loaded["store"].live_versions())


def test_in_sync(loaded, sites):
    assert reconcile(sites, loaded["store"], loaded["s3"], BUCKET).orphans == []


def _keys(aws, prefix):
    return [o["Key"] for o in aws["s3"].list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", [])]


def test_apply_withdraws(loaded, sites):
    report = reconcile(_without(sites, "example-news"), loaded["store"], loaded["s3"], BUCKET, apply=True)
    assert len(report.withdrawn) == 1
    assert _keys(loaded, f"{layout.KB_PREFIX}example-news/") == []  # out of the KB
    assert len(_keys(loaded, f"{layout.ARCHIVE_PREFIX}example-news/")) == 2  # history kept
    assert loaded["store"].latest(report.withdrawn[0]).status is Status.WITHDRAWN
    assert {r.doc_key.split("/")[0] for r in loaded["store"].live_versions()} == {"example-docs"}


def test_delete_removes_kb_objects(loaded, sites):
    report = reconcile(_without(sites, "example-news"), loaded["store"], loaded["s3"], BUCKET, delete=True)
    assert len(report.deleted_keys) == 2  # archived .md + sidecar
    assert _keys(loaded, f"{layout.KB_PREFIX}example-news/") == []
    assert _keys(loaded, f"{layout.ARCHIVE_PREFIX}example-news/") == []


def test_licensed_site_counts_as_removed(loaded, sites):
    news = sites.get("example-news").model_copy(update={"access": "licensed"})
    changed = sites.model_copy(update={"sites": [news if s.id == "example-news" else s for s in sites.sites]})
    assert [r.doc_key.split("/")[0] for r in reconcile(changed, loaded["store"], loaded["s3"], BUCKET).orphans] == [
        "example-news"]


def test_refuses_empty_list(loaded, sites):
    with pytest.raises(ValueError, match="empty"):
        reconcile(sites.model_copy(update={"sites": []}), loaded["store"], loaded["s3"], BUCKET, apply=True)


def _kb_attrs(aws, site_id):
    key = next(k for k in _keys(aws, f"{layout.KB_PREFIX}{site_id}/") if k.endswith(layout.METADATA_SUFFIX))
    return key, sidecar.read_sidecar(json.loads(aws["s3"].get_object(Bucket=BUCKET, Key=key)["Body"].read()))


def test_apply_static_metadata(loaded, sites, schema):
    site = sites.get("example-docs")
    edited = site.model_copy(update={"static_metadata": {**site.static_metadata, "agency": "Example Agency"}})
    changed = sites.model_copy(update={"sites": [edited if s.id == site.id else s for s in sites.sites]})
    key, before = _kb_attrs(loaded, site.id)

    report = apply_static_metadata(changed, loaded["s3"], BUCKET, schema)
    assert [(c.sidecar_key, c.changes) for c in report] == [(key, {"agency": (before["agency"], "Example Agency")})]
    assert _kb_attrs(loaded, site.id)[1] == before  # report only

    apply_static_metadata(changed, loaded["s3"], BUCKET, schema, apply=True)
    after = _kb_attrs(loaded, site.id)[1]
    assert after == {**before, "agency": "Example Agency"}  # nothing else changed
    assert apply_static_metadata(changed, loaded["s3"], BUCKET, schema) == []  # now in sync


def test_apply_static_metadata_skips_pipeline_attributes(loaded, sites, schema):
    site = sites.get("example-docs")
    # model_copy skips validation, like a site list that bypassed it
    forged = site.model_copy(update={"static_metadata": {**site.static_metadata, "status": "withdrawn", "site_id": "x"}})
    changed = sites.model_copy(update={"sites": [forged if s.id == site.id else s for s in sites.sites]})
    _, before = _kb_attrs(loaded, site.id)
    assert apply_static_metadata(changed, loaded["s3"], BUCKET, schema, apply=True) == []
    assert _kb_attrs(loaded, site.id)[1] == before


def test_reconcile_logs_the_withdrawal(loaded, sites):
    reconcile(_without(sites, "example-news"), loaded["store"], loaded["s3"], BUCKET, apply=True)
    events = [i for i in loaded["changes"].scan()["Items"] if i["event"] == "withdrawn"]
    assert [(i["site_id"], i["reason"]) for i in events] == [("example-news", "site removed from list")]
