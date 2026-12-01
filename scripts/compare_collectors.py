#!/usr/bin/env python3
"""Same-site quality comparison: Crawl4AI (repo collector, run locally) vs saved Firecrawl output.

    python scripts/compare_collectors.py \
        --sites examples/smoke/sites.yaml --truth examples/smoke/compare_truth.json \
        --extract-model us.amazon.nova-lite-v1:0 [--download]

* Firecrawl: no new crawl and no credits. --download copies the saved Firecrawl pages from
  the bucket's raw/ prefix (read-only) into .compare/firecrawl/. Firecrawl runtime per page is
  read from the webhook Lambda logs (crawl.started -> page written) when available.
* Crawl4AI: runs crawl2rag.collectors.crawl4ai locally with each site's settings (same
  depth and page limit, site.crawl4ai options). Output goes to .compare/crawl4ai/ only;
  nothing is written to S3, kb/ or the knowledge base.
* Metadata: Crawl4AI pages go through crawl2rag.extract (Bedrock) with the same metadata
  schema Firecrawl used. Both are scored field by field against the hand-checked truth.

Results: .compare/results.json and .compare/results.md (git-ignored; contains no account data).
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from pathlib import Path

from _common import ROOT, load_env

load_env()

import os  # noqa: E402

import psutil  # noqa: E402

from crawl2rag import layout, quality, sidecar  # noqa: E402
from crawl2rag.collectors.base import RunContext  # noqa: E402
from crawl2rag.collectors.crawl4ai import Crawl4AICollector  # noqa: E402
from crawl2rag.config import load_metadata_schema, load_sites  # noqa: E402
from crawl2rag.extract import from_env  # noqa: E402

OUT = ROOT / ".compare"
# Nova Lite on-demand list price (USD per 1M tokens); check the Bedrock pricing page.
PRICE_PER_M = {"us.amazon.nova-lite-v1:0": (0.06, 0.24), "us.amazon.nova-micro-v1:0": (0.035, 0.14)}


class PeakRss:
    """Peak resident memory of this process plus children (the Chromium processes)."""

    def __init__(self, interval: float = 0.1):
        self.interval, self.peak, self._stop = interval, 0, threading.Event()

    def _sample(self) -> None:
        me = psutil.Process()
        while not self._stop.is_set():
            total = 0
            for proc in [me, *me.children(recursive=True)]:
                try:
                    total += proc.memory_info().rss
                except psutil.Error:
                    pass
            self.peak = max(self.peak, total)
            time.sleep(self.interval)

    def __enter__(self):
        self._thread = threading.Thread(target=self._sample, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()


def download_firecrawl(site_ids: list[str]) -> None:
    import boto3

    s3, bucket = boto3.client("s3"), os.environ["BUCKET_NAME"]
    for site_id in site_ids:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{layout.RAW_PREFIX}{site_id}/"):
            for obj in page.get("Contents", []):
                dest = OUT / "firecrawl" / site_id / obj["Key"].rsplit("/", 1)[-1]
                dest.parent.mkdir(parents=True, exist_ok=True)
                s3.download_file(bucket, obj["Key"], str(dest))


def firecrawl_pages(site_id: str) -> list[dict]:
    pages = []
    for md in sorted((OUT / "firecrawl" / site_id).glob("*.md")):
        meta = sidecar.read_sidecar(json.loads(Path(f"{md}{layout.METADATA_SUFFIX}").read_text()))
        pages.append({"url": meta.get("source_url"), "markdown": md.read_text(encoding="utf-8"), "metadata": meta})
    return pages


def firecrawl_seconds(job_id: str | None) -> float | None:
    """crawl.started -> 'wrote' in the webhook logs; None if logs are not reachable."""
    if not job_id:
        return None
    try:
        import boto3

        logs = boto3.client("logs")
        group = logs.describe_log_groups(logGroupNamePrefix="Crawl2Rag-WebhookFn")["logGroups"][0]["logGroupName"]
        events = [e for page in logs.get_paginator("filter_log_events").paginate(
            logGroupName=group, filterPattern=f'"{job_id}"') for e in page["events"]]
        started = min(e["timestamp"] for e in events if "crawl.started" in e["message"])
        wrote = min(e["timestamp"] for e in events if "wrote" in e["message"])
        return round((wrote - started) / 1000, 1)
    except Exception:  # noqa: BLE001 - timing is informative only
        return None


def score(markdown: str, metadata: dict, truth: dict) -> dict:
    return {
        "noise": quality.noise(markdown),
        "structure": quality.structure(markdown),
        "completeness": quality.completeness(markdown, truth["key_sentences"]),
        "metadata": quality.metadata_score(metadata, truth["metadata"]),
        "metadata_values": {f: metadata.get(f) for f in quality.FIELDS},
    }


def same_page(a: str | None, b: str | None) -> bool:
    return bool(a and b) and layout.canonical_url(a).rstrip("/") == layout.canonical_url(b).rstrip("/")


def run(args) -> dict:
    sites = load_sites(args.sites)
    schema = load_metadata_schema(args.schema)
    truth = json.loads(Path(args.truth).read_text(encoding="utf-8"))
    run_ctx = RunContext("compare", sites, schema)
    extractor = from_env(schema, args.extract_model)
    collector = Crawl4AICollector()
    if args.download:
        download_firecrawl([s.id for s in sites.sites])

    results = {"extract_model": args.extract_model, "sites": {}}
    for site in sites.sites:
        if site.id not in truth:
            continue
        with PeakRss() as mem:
            started = time.perf_counter()
            pages = collector.collect(site, run_ctx)
            crawl_s = time.perf_counter() - started
        extract_s = 0.0
        for page in pages:
            t = time.perf_counter()
            page.extracted = extractor.extract(page.url, page.title, page.markdown) if extractor else {}
            extract_s += time.perf_counter() - t
            dest = OUT / "crawl4ai" / site.id / f"{layout.doc_slug(page.url)}.md"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(page.markdown, encoding="utf-8")
            Path(f"{dest}.extracted.json").write_text(json.dumps(page.extracted, ensure_ascii=False, indent=2))

        fc = firecrawl_pages(site.id)
        seed_fc = next((p for p in fc if same_page(p["url"], truth[site.id]["url"])), fc[0] if fc else None)
        seed_c4 = next((p for p in pages if same_page(p.url, truth[site.id]["url"])), pages[0] if pages else None)
        entry = {
            "url": truth[site.id]["url"],
            "crawl4ai": {
                "pages": len(pages),
                "extra_pages": [p.url for p in pages if p is not seed_c4],
                "seconds_per_page": round(crawl_s / max(len(pages), 1), 1),
                "extract_seconds_per_page": round(extract_s / max(len(pages), 1), 1),
                "peak_rss_mb": round(mem.peak / 2**20),
                **(score(seed_c4.markdown, seed_c4.extracted, truth[site.id]) if seed_c4 else {"error": "no page"}),
            },
            "firecrawl": {
                "pages": len(fc),
                "seconds_per_page": firecrawl_seconds(seed_fc["metadata"].get("job_id")) if seed_fc else None,
                "peak_rss_mb": None,  # SaaS: not measurable
                **(score(seed_fc["markdown"], seed_fc["metadata"], truth[site.id]) if seed_fc else {"error": "no page"}),
            },
        }
        results["sites"][site.id] = entry
        print(f"{site.id}: crawl4ai {len(pages)} page(s) in {crawl_s:.1f}s, peak {entry['crawl4ai']['peak_rss_mb']} MB")

    if extractor:
        u = extractor.usage
        price_in, price_out = PRICE_PER_M.get(args.extract_model, (None, None))
        cost = (u.input_tokens * price_in + u.output_tokens * price_out) / 1e6 if price_in is not None else None
        results["extraction_usage"] = {"calls": u.calls, "input_tokens": u.input_tokens,
                                       "output_tokens": u.output_tokens, "errors": u.errors,
                                       "estimated_usd": round(cost, 6) if cost is not None else None}
    return results


def markdown_table(results: dict) -> str:
    rows = [
        ("总字符数", lambda r: r["noise"]["chars"]),
        ("非空行数", lambda r: r["noise"]["lines"]),
        ("导航/样板行", lambda r: r["noise"]["boilerplate_lines"]),
        ("纯链接行 %", lambda r: r["noise"]["link_only_pct"]),
        ("标题数", lambda r: r["structure"]["headings"]),
        ("列表项", lambda r: r["structure"]["list_items"]),
        ("表格", lambda r: r["structure"]["tables"]),
        ("关键句命中", lambda r: f'{r["completeness"]["found"]}/{r["completeness"]["total"]}'),
        ("元数据字段匹配", lambda r: f'{r["metadata"]["matched"]}/{r["metadata"]["total"]}'),
        ("每页耗时 (s)", lambda r: r.get("seconds_per_page")),
        ("峰值内存 (MB)", lambda r: r.get("peak_rss_mb") or "n/a"),
    ]
    out = []
    for site_id, entry in results["sites"].items():
        out.append(f"\n### {site_id}\n\n| 指标 | Firecrawl | Crawl4AI |\n|---|---|---|")
        for label, get in rows:
            vals = []
            for key in ("firecrawl", "crawl4ai"):
                try:
                    vals.append(str(get(entry[key])))
                except (KeyError, TypeError):
                    vals.append("n/a")
            out.append(f"| {label} | {vals[0]} | {vals[1]} |")
        out.append("\n| 元数据字段 | 真值 | Firecrawl | Crawl4AI + LLM |\n|---|---|---|---|")
        for f in quality.FIELDS:
            cells = []
            for key in ("firecrawl", "crawl4ai"):
                ok = entry[key].get("metadata", {}).get("fields", {}).get(f)
                val = entry[key].get("metadata_values", {}).get(f)
                val = ", ".join(map(str, val)) if isinstance(val, list) else val
                cells.append(f"{'✅' if ok else '❌'} {val if val not in (None, '') else '—'}")
            cells_truth = entry.get("truth", {}).get(f)
            out.append(f"| {f} | {cells_truth if cells_truth is not None else '—'} | {cells[0]} | {cells[1]} |")
    return "\n".join(out) + "\n"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sites", default=str(ROOT / "examples/smoke/sites.yaml"))
    p.add_argument("--schema", default=str(ROOT / "config/metadata_schema.example.json"))
    p.add_argument("--truth", default=str(ROOT / "examples/smoke/compare_truth.json"))
    p.add_argument("--extract-model", default=os.environ.get("EXTRACT_MODEL_ID"))
    p.add_argument("--download", action="store_true", help="copy saved Firecrawl pages from raw/ (read-only)")
    args = p.parse_args()

    results = run(args)
    truth = json.loads(Path(args.truth).read_text(encoding="utf-8"))
    for site_id, entry in results["sites"].items():
        entry["truth"] = {k: (", ".join(v) if isinstance(v, list) else v) for k, v in truth[site_id]["metadata"].items()}
    OUT.mkdir(exist_ok=True)
    (OUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    table = markdown_table(results)
    (OUT / "results.md").write_text(table, encoding="utf-8")
    print(table)
    if "extraction_usage" in results:
        print("extraction:", json.dumps(results["extraction_usage"]))
    print(re.sub(r"\s+", " ", "Wrote .compare/results.json and .compare/results.md"))


if __name__ == "__main__":
    main()
