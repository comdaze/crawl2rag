"""Retire documents whose site left the site list (or became licensed).

Ported from bedrock-web-kb-brightdata (src/web_kb/s3_loader.reconcile and
scripts/7_reconcile.py, MIT-0, Copyright Amazon.com, Inc. or its affiliates).
Changed: the diff is site-level against the versions table. `apply=True` marks
documents `withdrawn` and moves them from kb/ to archive/, so the next ingestion job
drops their chunks while S3 and DynamoDB keep the history. `delete=True` also deletes
the archive copies. Page-level removals are handled by `process` when Firecrawl
change tracking reports `removed`.

Safety rules kept from the original: report-only by default, and refuse to run
against an empty site list, which would retire the whole corpus.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from crawl2rag import layout
from crawl2rag.config import Access, SiteList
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
