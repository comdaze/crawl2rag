"""Retire documents whose site left the site list (or became licensed).

Ported from bedrock-web-kb-brightdata (src/web_kb/s3_loader.reconcile and
scripts/7_reconcile.py, MIT-0, Copyright Amazon.com, Inc. or its affiliates).
Changed: the diff is site-level against the versions table. `apply=True` marks
documents `withdrawn` and moves them from kb/ to archive/, so the next ingestion job
drops their chunks while S3 and DynamoDB keep the history. `delete=True` also deletes
the archive copies. Page-level removals are handled by `process` when Firecrawl
change tracking reports `removed`.

`apply_static_metadata` is the metadata counterpart: `process` skips pages whose text
did not change, so an edit to a site's static_metadata reaches the current kb/ sidecars
only through it.

Safety rules kept from the original: report-only by default, and refuse to run
against an empty site list, which would retire the whole corpus.
"""

from __future__ import annotations
import json

from dataclasses import dataclass, field
from typing import Any

from crawl2rag import layout, sidecar
from crawl2rag.config import PIPELINE_ATTRIBUTES, Access, SiteList
from crawl2rag.processor import Sinks, withdraw_doc
from crawl2rag.versioning import VersionRecord, VersionStore


@dataclass
class ReconcileReport:
    orphans: list[VersionRecord] = field(default_factory=list)
    withdrawn: list[str] = field(default_factory=list)
    deleted_keys: list[str] = field(default_factory=list)


def expected_site_ids(sites: SiteList) -> set[str]:
    return {s.id for s in sites.sites if s.access is Access.PUBLIC}


def find_orphans(sites: SiteList, store: VersionStore) -> list[VersionRecord]:
    keep = expected_site_ids(sites)
    return sorted(
        (r for r in store.live_versions() if r.doc_key.split("/", 1)[0] not in keep),
        key=lambda r: r.doc_key,
    )


def reconcile(sites: SiteList, store: VersionStore, s3: Any, bucket: str, apply: bool = False,
              delete: bool = False, sinks: Sinks | None = None) -> ReconcileReport:
    if not sites.sites:
        raise ValueError("site list is empty; refusing to reconcile (it would retire everything)")
    report = ReconcileReport(orphans=find_orphans(sites, store))
    if not (apply or delete):
        return report
    for record in report.orphans:
        withdraw_doc(s3, bucket, record, store, sinks, reason="site removed from list")
        report.withdrawn.append(record.doc_key)
        if delete:
            keys = [o["Key"]
                    for prefix in (f"{layout.KB_PREFIX}{record.doc_key}/", f"{layout.ARCHIVE_PREFIX}{record.doc_key}/")
                    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
                    for o in page.get("Contents", [])]
            for start in range(0, len(keys), 1000):  # DeleteObjects takes at most 1000 keys
                s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in keys[start:start + 1000]]})
            report.deleted_keys += keys
    return report


@dataclass
class MetadataChange:
    sidecar_key: str
    changes: dict[str, tuple[Any, Any]]  # attribute -> (old, new)


def apply_static_metadata(sites: SiteList, s3: Any, bucket: str, schema: dict[str, Any],
                          apply: bool = False) -> list[MetadataChange]:
    """Set each site's static_metadata on the sidecars of its current kb/ versions.

    Only the attributes named in static_metadata are touched; the rest of each sidecar is
    kept as written by `process`. Report-only unless `apply`.
    """
    # Never touch pipeline-owned attributes, even if a site list bypassed validation.
    owned = PIPELINE_ATTRIBUTES | {k for k, spec in schema.get("properties", {}).items()
                                   if spec.get("x-source") == "pipeline"}
    static = {s.id: {k: v for k, v in s.static_metadata.items() if k not in owned}
              for s in sites.sites if s.static_metadata}
    found: list[MetadataChange] = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=layout.KB_PREFIX):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            site_id = key[len(layout.KB_PREFIX):].split("/", 1)[0]
            if not key.endswith(layout.METADATA_SUFFIX) or site_id not in static:
                continue
            doc = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            current = sidecar.read_sidecar(doc)
            changes = {k: (current.get(k), v) for k, v in static[site_id].items() if current.get(k) != v}
            if not changes:
                continue
            found.append(MetadataChange(key, changes))
            if apply:
                typed = sidecar.build_sidecar({k: new for k, (_, new) in changes.items()}, schema)
                doc.setdefault("metadataAttributes", {}).update(typed["metadataAttributes"])
                s3.put_object(Bucket=bucket, Key=key, Body=sidecar.dumps(doc).encode("utf-8"),
                              ContentType="application/json")
    return found
