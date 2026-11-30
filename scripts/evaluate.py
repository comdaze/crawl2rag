#!/usr/bin/env python3
"""Score retrieval on a golden set (hit@k, MRR).

    python scripts/evaluate.py eval/golden.example.json --k 5 --current-only --min-hit-rate 0.8

Needs KB_ID (and AWS credentials). Adapted from bedrock-web-kb-brightdata
scripts/5_evaluate.py (MIT-0).
"""

import argparse
import sys

from _common import load_env, need

load_env()

import boto3  # noqa: E402

from crawl2rag.evaluate import bedrock_retriever, evaluate, load_golden  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("golden")
    p.add_argument("--k", type=int, default=5)
    p.add_argument("--current-only", action="store_true", help="filter status = current")
    p.add_argument("--min-hit-rate", type=float, default=None, help="exit 1 below this")
    p.add_argument("--vector-kb", action="store_true", help="customer-managed (VECTOR) KB instead of managed")
    args = p.parse_args()

    retrieve = bedrock_retriever(need("KB_ID"), boto3.client("bedrock-agent-runtime"), managed=not args.vector_kb)
    report = evaluate(load_golden(args.golden), retrieve, args.k, args.current_only)
    print(report.render())
    if args.min_hit_rate is not None and report.hit_rate < args.min_hit_rate:
        sys.exit(1)


if __name__ == "__main__":
    main()
