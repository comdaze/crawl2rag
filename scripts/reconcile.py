#!/usr/bin/env python3
"""Retire documents whose site was removed from the site list (or became licensed).

    python scripts/reconcile.py config/sites.yaml            # report only, exit 1 on drift
    python scripts/reconcile.py config/sites.yaml --apply    # mark them withdrawn
    python scripts/reconcile.py config/sites.yaml --delete   # withdraw and delete kb/ objects

Then run scripts/sync.py (or wait for the ingest Lambda) so the KB picks up the change.
Adapted from bedrock-web-kb-brightdata scripts/7_reconcile.py (MIT-0).
"""

import argparse
import os
import sys

from _common import load_env, need

load_env()

import boto3  # noqa: E402

from crawl2rag.config import load_sites  # noqa: E402
from crawl2rag.reconcile import reconcile  # noqa: E402
from crawl2rag.versioning import VersionStore  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("sites_file")
    p.add_argument("--apply", action="store_true", help="mark orphans withdrawn")
    p.add_argument("--delete", action="store_true", help="also delete their kb/ objects")
    args = p.parse_args()

    sites = load_sites(args.sites_file)
    ddb = boto3.resource("dynamodb")
    changes = os.environ.get("CHANGES_TABLE_NAME")  # written to .env by create_kb.py; older stacks lack it
    store = VersionStore(ddb.Table(need("TABLE_NAME")), changes_table=ddb.Table(changes) if changes else None)
    report = reconcile(sites, store, boto3.client("s3"), need("BUCKET_NAME"), args.apply, args.delete)
    if not report.orphans:
        print(f"in sync: every live document belongs to one of {len(sites.sites)} sites")
        return
    verb = "withdrawn" if (args.apply or args.delete) else "orphaned (re-run with --apply or --delete)"
    print(f"{len(report.orphans)} live document(s) {verb}:")
    for record in report.orphans[:30]:
        print(f"  - {record.doc_key} v{record.version} {record.source_url}")
    if len(report.orphans) > 30:
        print(f"  ... and {len(report.orphans) - 30} more")
    if report.deleted_keys:
        print(f"deleted {len(report.deleted_keys)} kb/ object(s)")
    if not (args.apply or args.delete):
        sys.exit(1)  # non-zero so a scheduled check notices drift


if __name__ == "__main__":
    main()
