#!/usr/bin/env python3
"""Re-apply each site's static_metadata to the sidecars of its current kb/ versions.
    python scripts/apply_static_metadata.py config/sites.yaml          # report only, exit 1 on drift
    python scripts/apply_static_metadata.py config/sites.yaml --apply  # rewrite the sidecars
`process` skips pages whose text did not change, so after editing static_metadata in the
site list (or after upgrading from a version where extracted values won) the current
documents keep their old values until this runs. Then run scripts/sync.py so the KB
picks up the metadata. Use the schema the stack was deployed with (--schema).
"""
import argparse
import sys
from _common import load_env, need
load_env()
import boto3  # noqa: E402
from crawl2rag.config import load_metadata_schema, load_sites  # noqa: E402
from crawl2rag.reconcile import apply_static_metadata  # noqa: E402
def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("sites_file")
    p.add_argument("--schema", default="config/metadata_schema.example.json")
    p.add_argument("--apply", action="store_true", help="rewrite the sidecars")
    args = p.parse_args()
    changes = apply_static_metadata(load_sites(args.sites_file), boto3.client("s3"), need("BUCKET_NAME"),
                                    load_metadata_schema(args.schema), apply=args.apply)
    if not changes:
        print("in sync: current kb/ sidecars match static_metadata")
        return
    verb = "updated" if args.apply else "differ (re-run with --apply)"
    print(f"{len(changes)} sidecar(s) {verb}:")
    for c in changes:
        diffs = ", ".join(f"{k}: {old!r} -> {new!r}" for k, (old, new) in c.changes.items())
        print(f"  - {c.sidecar_key}: {diffs}")
    if not args.apply:
        sys.exit(1)
if __name__ == "__main__":
    main()
