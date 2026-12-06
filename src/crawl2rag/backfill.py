"""Backfill lifecycle fields and the change log for versions written before they existed.

Versions written before 2026-12 have no created_at, status_changed_at, reason or
retire_reason, and no change log items. The bucket is versioned, so the times survive in
S3: a version was created when its kb/ object was first written, and retired when its
archive/ copy was first written. Reasons follow from the version history, except why a
document was withdrawn, which was never stored ("not recorded").

Only missing fields are filled and change log items are written only if absent, so a
second run changes nothing.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from crawl2rag import layout, sidecar
from crawl2rag.versioning import Event, Status, VersionRecord, VersionStore, change_item

NOT_RECORDED = "not recorded"


@dataclass
class BackfillReport:
    versions_updated: list[tuple[str, int, dict[str, Any]]] = field(default_factory=list)
    events_written: int = 0
    events_present: int = 0


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def first_written(s3: Any, bucket: str, key: str) -> str | None:
    """Time the object was first written, from its oldest S3 version (None if never)."""
    times = []
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=key):
        times += [v["LastModified"] for v in page.get("Versions", []) if v["Key"] == key]
    return _iso(min(times)) if times else None


def _sidecar_attrs(s3: Any, bucket: str, md_key: str) -> dict[str, Any]:
    try:
        body = s3.get_object(Bucket=bucket, Key=layout.sidecar_key(md_key))["Body"].read()
        return sidecar.read_sidecar(json.loads(body))
    except s3.exceptions.NoSuchKey:
        return {}


def _crawl_day(record: VersionRecord) -> str:
    d = str(record.crawl_date)
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}T00:00:00.000Z" if len(d) == 8 else "1970-01-01T00:00:00.000Z"


def backfill(store: VersionStore, s3: Any, bucket: str, apply: bool = False) -> BackfillReport:
    report = BackfillReport()
    by_doc: dict[str, list[VersionRecord]] = {}
    for record in store.all_versions():
        by_doc.setdefault(record.doc_key, []).append(record)

    for doc_key, versions in sorted(by_doc.items()):
        versions.sort(key=lambda r: r.version)
        # title / collector: the version's own sidecar, else any sidecar of the document
        sidecars = {}
        for r in versions:
            attrs = _sidecar_attrs(s3, bucket, r.kb_key) or (
                _sidecar_attrs(s3, bucket, r.archived_key) if r.archived_key else {})
            sidecars[r.version] = attrs
        fallback = next((a for a in reversed(list(sidecars.values())) if a.get("title")), {})

        created: dict[int, str] = {}
        for r in versions:
            created[r.version] = r.created_at or first_written(s3, bucket, r.kb_key) or _crawl_day(r)
        for i, r in enumerate(versions):
            prev = versions[i - 1] if i else None
            nxt = versions[i + 1] if i + 1 < len(versions) else None
            fill: dict[str, Any] = {}
            if not r.created_at:
                fill["created_at"] = created[r.version]
            if not r.reason:
                fill["reason"] = ("first version" if prev is None else
                                  "content changed" if prev.status is Status.SUPERSEDED else
                                  f"reappeared after {prev.status}")
            if not r.status_changed_at:
                if r.status in (Status.CURRENT, Status.DRAFT):
                    fill["status_changed_at"] = created[r.version]
                else:
                    archived = first_written(s3, bucket, r.archived_key) if r.archived_key else None
                    succ = created[nxt.version] if nxt and r.status is Status.SUPERSEDED else None
                    fill["status_changed_at"] = archived or succ or created[r.version]
            if not r.retire_reason and r.status in (Status.SUPERSEDED, Status.WITHDRAWN):
                fill["retire_reason"] = "content changed" if r.status is Status.SUPERSEDED else NOT_RECORDED
            attrs = sidecars[r.version] or fallback
            if not r.title and (attrs.get("title") or fallback.get("title")):
                fill["title"] = attrs.get("title") or fallback.get("title")
            if not r.collector and attrs.get("collector"):
                fill["collector"] = attrs["collector"]
            if fill:
                report.versions_updated.append((doc_key, r.version, fill))
                if apply:
                    names = {f"#{k}": k for k in fill}
                    store.table.update_item(
                        Key={"doc_key": doc_key, "version": r.version},
                        UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fill),
                        ExpressionAttributeNames=names,
                        ExpressionAttributeValues={f":{k}": v for k, v in fill.items()},
                    )
            for k, v in fill.items():
                setattr(r, k, v)

        if store.changes_table is None:
            continue
        for i, r in enumerate(versions):
            prev = versions[i - 1] if i else None
            event = (Event.CREATED if prev is None else
                     Event.UPDATED if prev.status is Status.SUPERSEDED else Event.REAPPEARED)
            detail = {"title": r.title, "source_url": r.source_url, "collector": r.collector}
            items = [change_item(event, r.created_at, doc_key, r.version, r.reason,
                                 prev.version if prev else None, detail)]
            if r.status is Status.WITHDRAWN:
                items.append(change_item(Event.WITHDRAWN, r.status_changed_at, doc_key, r.version,
                                         r.retire_reason, None, detail))
            for item in items:
                exists = store.changes_table.get_item(Key={"day": item["day"], "sk": item["sk"]}).get("Item")
                if exists:
                    report.events_present += 1
                    continue
                report.events_written += 1
                if apply:
                    store.changes_table.put_item(Item=item, ConditionExpression="attribute_not_exists(sk)")
    return report
