#!/usr/bin/env python3
"""Fill in lifecycle fields and change log items for versions written before they existed.
    python scripts/backfill_lifecycle.py            # report only, exit 1 if anything is missing
    python scripts/backfill_lifecycle.py --apply    # write them
Times come from the S3 version history of each version's kb/ and archive/ objects (the bucket
is versioned). Why an old version was withdrawn was never stored; it is recorded as
"not recorded". Safe to run again: only missing fields and missing change log items are written.
"""
import argparse
import sys

from _common import load_env, need

load_env()

import boto3  # noqa: E402

from crawl2rag.backfill import backfill  # noqa: E402
from crawl2rag.versioning import VersionStore  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="write the missing fields and change log items")
    args = p.parse_args()
    ddb = boto3.resource("dynamodb")
    store = VersionStore(ddb.Table(need("TABLE_NAME")), changes_table=ddb.Table(need("CHANGES_TABLE_NAME")))
    report = backfill(store, boto3.client("s3"), need("BUCKET_NAME"), apply=args.apply)
    verb = "updated" if args.apply else "to update"
    print(f"{len(report.versions_updated)} version(s) {verb}:")
    for doc_key, version, fill in report.versions_updated:
        shown = ", ".join(f"{k}={v}" for k, v in fill.items() if k != "title")
        print(f"  - {doc_key} v{version}: {shown}")
    print(f"change log: {report.events_written} item(s) {'written' if args.apply else 'to write'}, "
          f"{report.events_present} already present")
    if not args.apply and (report.versions_updated or report.events_written):
        sys.exit(1)


if __name__ == "__main__":
    main()
