"""Self-hosted Crawl4AI collector, run as an ECS Fargate task.

Use it for China-region sites (the Firecrawl SaaS runs outside China) and for large
backfills that do not fit a Lambda's 15 minutes.

* In Lambda, `submit` only starts a Fargate task (ecs:RunTask) and returns.
* In the container, `python -m crawl2rag.collectors.crawl4ai --site-id ID` crawls and
  writes raw Markdown + sidecars, which the normal `process` Lambda then picks up.

The deep-crawl setup (BFS strategy, scope filter, PruningContentFilter, robots.txt,
polite delays) is adapted from sample-crawl4ai-bedrock-knowledge-base
(crawl4ai_bedrock_kb/crawl.py, MIT-0, Copyright Amazon.com, Inc. or its affiliates).
Changed: per-site include/exclude regexes on the URL path (same semantics as
Firecrawl includePaths/excludePaths), per-site page handling (site.crawl4ai:
target_elements, excluded_selector, wait_for), optional Bedrock metadata extraction
(crawl2rag.extract) and output through RawWriter.

Crawl4AI is Apache-2.0 with an attribution requirement; see NOTICE.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

from crawl2rag import layout
from crawl2rag.collectors.base import Collector, Page, RunContext, SubmitResult
from crawl2rag.config import CollectorType, Site

logger = logging.getLogger(__name__)


def in_scope(url: str, site: Site) -> bool:
    """Same host, under the seed path, and matching include/exclude path regexes."""
    if (urlsplit(url).hostname or "").lower() != site.host:
        return False
    path = urlsplit(layout.canonical_url(url)).path
    root = urlsplit(layout.canonical_url(site.url)).path.rstrip("/")
    if root and path != root and not path.startswith(root + "/"):
        return False
    if site.include_paths and not any(re.search(p, path) for p in site.include_paths):
        return path == (root or "/")  # the seed itself is always allowed
    return not any(re.search(p, path) for p in site.exclude_paths)


class Crawl4AICollector(Collector):
    name = "crawl4ai"

    def __init__(self, ecs: Any = None, task_settings: dict[str, Any] | None = None):
        self.ecs = ecs
        self.task = task_settings or {}

    @classmethod
    def from_env(cls, ecs: Any) -> Crawl4AICollector:
        settings = {
            "cluster": os.environ.get("ECS_CLUSTER_ARN", ""),
            "task_definition": os.environ.get("ECS_TASK_DEFINITION_ARN", ""),
            "container": os.environ.get("ECS_CONTAINER_NAME", "crawler"),
            "subnets": [s for s in os.environ.get("ECS_SUBNET_IDS", "").split(",") if s],
            "security_groups": [s for s in os.environ.get("ECS_SECURITY_GROUP_IDS", "").split(",") if s],
            "assign_public_ip": os.environ.get("ECS_ASSIGN_PUBLIC_IP", "ENABLED"),
        }
        return cls(ecs, settings)

    def submit(self, site: Site, run: RunContext) -> SubmitResult:
        if not self.task.get("cluster") or not self.task.get("task_definition"):
            return SubmitResult("skipped", detail="Fargate collector is not deployed (enable_fargate=false)")
        resp = self.ecs.run_task(
            cluster=self.task["cluster"],
            taskDefinition=self.task["task_definition"],
            launchType="FARGATE",
            count=1,
            networkConfiguration={
                "awsvpcConfiguration": {
                    "subnets": self.task["subnets"],
                    "securityGroups": self.task["security_groups"],
                    "assignPublicIp": self.task["assign_public_ip"],
                }
            },
            overrides={
                "containerOverrides": [
                    {
                        "name": self.task["container"],
                        "command": ["--site-id", site.id, "--run-id", run.run_id],
                    }
                ]
            },
            tags=[{"key": "site_id", "value": site.id}],
        )
        failures = resp.get("failures") or []
        if failures:
            raise RuntimeError(f"ecs:RunTask failed for {site.id}: {failures}")
        return SubmitResult("submitted", job_id=resp["tasks"][0]["taskArn"])

    def collect(self, site: Site, run: RunContext, limit: int | None = None, extractor: Any = None) -> list[Page]:
        pages = asyncio.run(self._crawl(site, run, limit or run.sites.limit(site)))
        if extractor is not None:  # optional LLM metadata (crawl2rag.extract)
            for page in pages:
                page.extracted = extractor.extract(page.url, page.title, page.markdown)
        return pages

    @staticmethod
    def run_config_kwargs(site: Site) -> dict[str, Any]:
        """Per-site page handling; kept separate so it can be tested without a browser."""
        opts = site.crawl4ai
        kwargs: dict[str, Any] = {
            "remove_overlay_elements": opts.remove_overlay_elements,
            "delay_before_return_html": opts.delay_before_return_html,
        }
        if opts.target_elements:
            kwargs["target_elements"] = opts.target_elements
        if opts.excluded_selector:
            kwargs["excluded_selector"] = opts.excluded_selector
        if opts.wait_for:
            kwargs["wait_for"] = opts.wait_for
        return kwargs

    async def _crawl(self, site: Site, run: RunContext, limit: int) -> list[Page]:
        # Imported lazily: the Lambda package does not ship Crawl4AI.
        from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
        from crawl4ai.content_filter_strategy import PruningContentFilter
        from crawl4ai.deep_crawling import BFSDeepCrawlStrategy
        from crawl4ai.deep_crawling.filters import FilterChain, URLFilter
        from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

        class SiteScopeFilter(URLFilter):
            def __init__(self) -> None:
                super().__init__(name="site-scope")

            def apply(self, url: str) -> bool:
                passed = in_scope(url, site)
                self._update_stats(passed)
                return passed

        config = CrawlerRunConfig(
            deep_crawl_strategy=BFSDeepCrawlStrategy(
                max_depth=run.sites.max_depth(site),
                max_pages=limit,
                filter_chain=FilterChain([SiteScopeFilter()]),
            ),
            markdown_generator=DefaultMarkdownGenerator(content_filter=PruningContentFilter()),
            check_robots_txt=True,
            cache_mode=CacheMode.BYPASS,
            page_timeout=60_000,
            mean_delay=1.0,
            max_range=0,
            semaphore_count=1,
            **self.run_config_kwargs(site),
        )
        pages: list[Page] = []
        seen: set[str] = set()
        async with AsyncWebCrawler(config=BrowserConfig(headless=True)) as crawler:
            results = await crawler.arun(url=site.url, config=config)
            for result in results if isinstance(results, list) else [results]:
                url = getattr(result, "redirected_url", None) or result.url
                canonical = layout.canonical_url(url)
                if canonical in seen or not result.success or not in_scope(url, site):
                    continue
                seen.add(canonical)
                md = result.markdown
                fit = getattr(md, "fit_markdown", None)
                raw = getattr(md, "raw_markdown", None) or (md if isinstance(md, str) else "")
                text = (raw if site.crawl4ai.markdown == "raw" else fit or raw) or ""
                if text.strip():
                    title = (result.metadata or {}).get("title") or ""
                    pages.append(Page(url=url, markdown=text, title=title))
        return pages


def main(argv: list[str] | None = None) -> None:
    import boto3

    from crawl2rag.config import load_metadata_schema, load_sites
    from crawl2rag.storage import RawWriter

    parser = argparse.ArgumentParser(description="Crawl sites with Crawl4AI into the raw S3 prefix.")
    parser.add_argument("--site-id", action="append", default=[], help="repeatable")
    parser.add_argument("--all", action="store_true", help="every crawl4ai site (backfill)")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--limit", type=int, default=None, help="override the page limit")
    parser.add_argument("--extract-model", default=os.environ.get("EXTRACT_MODEL_ID"),
                        help="Bedrock model or inference profile for metadata extraction (off if unset)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO)
    print(  # attribution required by the Crawl4AI license, shown in CLI output
        "This product includes software developed by UncleCode (https://x.com/unclecode) "
        "as part of the Crawl4AI project (https://github.com/unclecode/crawl4ai)."
    )
    sites = load_sites(os.environ["SITES_CONFIG"])
    schema = load_metadata_schema(os.environ["METADATA_SCHEMA"])
    run = RunContext(args.run_id or uuid.uuid4().hex, sites, schema)
    writer = RawWriter(boto3.client("s3"), os.environ["BUCKET_NAME"], schema)

    targets = [s for s in sites.sites if s.collector is CollectorType.CRAWL4AI] if args.all else []
    targets += [s for s in (sites.get(i) for i in args.site_id) if s]
    if not targets:
        raise SystemExit("no matching sites; pass --site-id or --all")
    from crawl2rag.extract import from_env

    extractor = from_env(schema, args.extract_model)
    collector = Crawl4AICollector()
    for site in targets:
        pages = collector.collect(site, run, args.limit, extractor)
        written = sum(1 for p in pages if writer.write(site, p, collector.name, run.run_id))
        logger.info("%s: %d page(s) crawled, %d written", site.id, len(pages), written)


if __name__ == "__main__":
    main()
