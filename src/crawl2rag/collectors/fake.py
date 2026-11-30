"""Deterministic in-memory collector for tests and the local dry run."""

from __future__ import annotations

from crawl2rag.collectors.base import Collector, Page, RunContext, SubmitResult
from crawl2rag.config import Site


class FakeCollector(Collector):
    name = "fake"

    def __init__(self, writer, pages_per_site: int = 2, revision: int = 1):
        self.writer = writer
        self.pages_per_site = pages_per_site
        self.revision = revision  # bump to simulate a content change on page 0

    def collect(self, site: Site, run: RunContext) -> list[Page]:
        base = site.url.rstrip("/")
        pages = []
        for i in range(self.pages_per_site):
            rev = self.revision if i == 0 else 1
            pages.append(
                Page(
                    url=f"{base}/doc-{i}",
                    title=f"{site.name} document {i}",
                    markdown=f"# {site.name} document {i}\n\nRevision {rev}. Sample text for {site.id}.\n",
                    extracted={"title": f"{site.name} document {i}", "publish_date": "2025-01-15",
                               "topics": ["sample", site.category]},
                    change_status="new",
                )
            )
        return pages

    def submit(self, site: Site, run: RunContext) -> SubmitResult:
        pages = self.collect(site, run)
        written = sum(1 for p in pages if self.writer.write(site, p, self.name, run.run_id))
        return SubmitResult("collected", pages=written)
