import json

from crawl2rag import layout, sidecar
from crawl2rag.collectors.base import Page
from crawl2rag.processor import process_raw
from crawl2rag.storage import RawWriter
from crawl2rag.versioning import Action, Status, VersionRecord, plan_transition
from tests.conftest import BUCKET


def rec(version=1, h="h1", status=Status.CURRENT):
    return VersionRecord("s/doc", version, h, status, "https://example.com/doc", 20260101)


def test_plan_first_version():
    plan = plan_transition(None, "h1")
    assert (plan.action, plan.new_version, plan.new_status) == (Action.CREATE, 1, Status.CURRENT)


def test_plan_draft_hint():
    assert plan_transition(None, "h1", status_hint="draft").new_status is Status.DRAFT
    assert plan_transition(None, "h1", status_hint="nonsense").new_status is Status.CURRENT


def test_plan_unchanged_skips():
    assert plan_transition(rec(), "h1").action is Action.SKIP


def test_plan_changed_supersedes():
    plan = plan_transition(rec(version=3), "h2")
    assert plan.action is Action.CREATE and plan.new_version == 4
    assert plan.retire == [(3, Status.SUPERSEDED)]


def test_plan_removed_withdraws_and_reappears():
    plan = plan_transition(rec(), "h1", change_status="removed")
    assert plan.action is Action.WITHDRAW and plan.retire == [(1, Status.WITHDRAWN)]
    assert plan_transition(rec(status=Status.WITHDRAWN), "h1", change_status="removed").action is Action.SKIP
    back = plan_transition(rec(status=Status.WITHDRAWN), "h1")
    assert back.action is Action.CREATE and back.new_version == 2 and back.retire == []


def _write(aws, schema, site, markdown, url="https://example.com/docs/a", change="changed", hint=None):
    page = Page(url=url, markdown=markdown, title="A", change_status=change,
                extracted={"status": hint} if hint else {})
    return RawWriter(aws["s3"], BUCKET, schema).write(site, page, "test")


def _kb_status(aws, key):
    doc = json.loads(aws["s3"].get_object(Bucket=BUCKET, Key=layout.sidecar_key(key))["Body"].read())
    return sidecar.read_sidecar(doc)["status"]


def test_process_lifecycle(aws, schema, sites):
    site = sites.get("example-docs")
    store = aws["store"]

    key = _write(aws, schema, site, "# A\n\nv1")
    first = process_raw(aws["s3"], BUCKET, key, store, schema)
    assert (first.action, first.version, first.status) == ("create", 1, "current")

    same = process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "# A\n\n  v1 \n"), store, schema)
    assert same.action == "skip" and same.reason == "unchanged content"  # whitespace-only change

    second = process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "# A\n\nv2"), store, schema)
    assert (second.action, second.version) == ("create", 2)
    history = {r.version: r for r in store.history(first.doc_key)}
    assert history[1].status is Status.SUPERSEDED and history[1].superseded_by == 2
    assert history[2].status is Status.CURRENT and history[2].supersedes == 1
    assert _kb_status(aws, layout.kb_key(first.doc_key, 1)) == "superseded"
    assert _kb_status(aws, layout.kb_key(first.doc_key, 2)) == "current"

    gone = process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "", change="removed"), store, schema)
    assert gone.action == "withdraw"
    assert store.latest(first.doc_key).status is Status.WITHDRAWN
    assert _kb_status(aws, layout.kb_key(first.doc_key, 2)) == "withdrawn"


def test_process_skips_exact_duplicate_under_other_url(aws, schema, sites):
    site = sites.get("example-docs")
    process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "# Same"), aws["store"], schema)
    dup = process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "# Same", url="https://example.com/docs/print"),
                      aws["store"], schema)
    assert dup.action == "skip" and dup.reason.startswith("exact duplicate of")


def test_process_draft_from_extraction(aws, schema, sites):
    site = sites.get("example-docs")
    out = process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "# Draft", hint="draft"), aws["store"], schema)
    assert out.status == "draft"
