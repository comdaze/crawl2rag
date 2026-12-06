import json

from crawl2rag import layout, sidecar
from crawl2rag.collectors.base import Page
from crawl2rag.processor import process_raw
from crawl2rag.storage import RawWriter
from crawl2rag.versioning import Action, Status, VersionRecord, VersionStore, plan_transition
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


def _write(aws, schema, site, markdown, url="https://example.com/docs/a", change="changed"):
    page = Page(url=url, markdown=markdown, title="A", change_status=change)
    return RawWriter(aws["s3"], BUCKET, schema).write(site, page, "test")


def _status(aws, key):
    doc = json.loads(aws["s3"].get_object(Bucket=BUCKET, Key=layout.sidecar_key(key))["Body"].read())
    return sidecar.read_sidecar(doc)["status"]


def _kb_keys(aws):
    resp = aws["s3"].list_objects_v2(Bucket=BUCKET, Prefix=layout.KB_PREFIX)
    return sorted(o["Key"] for o in resp.get("Contents", []))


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
    # kb/ holds only the live version; v1 moved to archive/ with its status updated
    v2 = layout.kb_key(first.doc_key, 2)
    assert _kb_keys(aws) == [v2, layout.sidecar_key(v2)]
    assert _status(aws, v2) == "current"
    assert _status(aws, layout.archive_key(first.doc_key, 1)) == "superseded"
    assert history[1].archived_key == layout.archive_key(first.doc_key, 1)
    archived = aws["s3"].get_object(Bucket=BUCKET, Key=layout.archive_key(first.doc_key, 1))["Body"].read()
    assert archived == b"# A\n\nv1"

    gone = process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "", change="removed"), store, schema)
    assert gone.action == "withdraw"
    assert store.latest(first.doc_key).status is Status.WITHDRAWN
    assert _kb_keys(aws) == []
    assert _status(aws, layout.archive_key(first.doc_key, 2)) == "withdrawn"


def test_archive_move_is_idempotent(aws, schema, sites):
    from crawl2rag.processor import archive_version

    site = sites.get("example-docs")
    out = process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "# A"), aws["store"], schema)
    for _ in range(2):  # a retry after a crash must not fail
        archive_version(aws["s3"], BUCKET, out.doc_key, 1, Status.SUPERSEDED, 2)
    assert _kb_keys(aws) == []
    assert _status(aws, layout.archive_key(out.doc_key, 1)) == "superseded"


def test_process_skips_exact_duplicate_under_other_url(aws, schema, sites):
    site = sites.get("example-docs")
    process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "# Same"), aws["store"], schema)
    dup = process_raw(aws["s3"], BUCKET, _write(aws, schema, site, "# Same", url="https://example.com/docs/print"),
                      aws["store"], schema)
    assert dup.action == "skip" and dup.reason.startswith("exact duplicate of")


def test_extracted_draft_label_does_not_set_lifecycle(aws, schema, sites):
    site = sites.get("example-docs")
    page = Page(url="https://example.com/docs/d", markdown="# Draft", change_status="new",
                extracted={"doc_status": "draft", "status": "draft"})
    key = RawWriter(aws["s3"], BUCKET, schema).write(site, page, "test")
    out = process_raw(aws["s3"], BUCKET, key, aws["store"], schema)
    assert out.status == "current"
    attrs = sidecar.read_sidecar(json.loads(aws["s3"].get_object(
        Bucket=BUCKET, Key=layout.sidecar_key(layout.kb_key(out.doc_key, 1)))["Body"].read()))
    assert attrs["doc_status"] == "draft" and attrs["status"] == "current"


def test_lifecycle_fields_and_change_log(aws, schema, sites):
    site = sites.get("example-docs")
    ticks = iter(f"2026-12-0{d}T08:00:00.000Z" for d in range(1, 10))
    store = VersionStore(aws["table"], changes_table=aws["changes"], clock=lambda: next(ticks))

    def crawl(markdown, change="changed"):
        return process_raw(aws["s3"], BUCKET, _write(aws, schema, site, markdown, change=change), store, schema)

    doc = crawl("# A\n\nv1").doc_key               # 12-01 created
    crawl("# A\n\nv1")                             # unchanged: no clock tick, no event
    crawl("# A\n\nv2")                             # 12-02 updated
    crawl("", change="removed")                    # 12-03 withdrawn
    crawl("# A\n\nv3")                             # 12-04 reappeared

    h = {r.version: r for r in store.history(doc)}
    assert (h[1].created_at, h[1].reason) == ("2026-12-01T08:00:00.000Z", "first version")
    assert (h[1].status, h[1].status_changed_at, h[1].retire_reason) == (
        Status.SUPERSEDED, "2026-12-02T08:00:00.000Z", "content changed")
    assert (h[2].status, h[2].status_changed_at, h[2].retire_reason) == (
        Status.WITHDRAWN, "2026-12-03T08:00:00.000Z", "page removed")
    assert (h[3].reason, h[3].status, h[3].title, h[3].collector) == ("reappeared after withdrawn", Status.CURRENT, "A", "test")

    events = [(i["day"], i["event"], int(i["version"]), i.get("previous_version"))
              for day in ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04") for i in store.changes(day)]
    assert events == [("2026-12-01", "created", 1, None), ("2026-12-02", "updated", 2, 1),
                      ("2026-12-03", "withdrawn", 2, None), ("2026-12-04", "reappeared", 3, 2)]
    item = store.changes("2026-12-02")[0]
    assert (item["site_id"], item["title"], item["reason"]) == ("example-docs", "A", "content changed")


def test_no_change_log_without_table(aws, schema, sites):
    store = VersionStore(aws["table"])
    out = process_raw(aws["s3"], BUCKET, _write(aws, schema, sites.get("example-docs"), "# A"), store, schema)
    assert out.action == "create" and store.latest(out.doc_key).created_at
    assert aws["changes"].scan()["Items"] == []
