"""Collector interface.

A collector either
  * submits an asynchronous job and returns at once (Firecrawl crawl, Fargate task), or
  * collects pages synchronously (single-page scrape, the Crawl4AI task, the fake collector).

Every collected page goes through `RawWriter`, so all collectors produce the same
raw Markdown + sidecar layout and the same `process` step handles them.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from crawl2rag.config import Site, SiteList


@dataclass
class Page:
    url: str
    markdown: str
    title: str = ""
    extracted: dict[str, Any] = field(default_factory=dict)
    change_status: str | None = None  # new | same | changed | removed (Firecrawl changeTracking)


@dataclass
class SubmitResult:
    status: str  # submitted | collected | skipped
    job_id: str | None = None
    pages: int = 0
    detail: str = ""


@dataclass
class RunContext:
    run_id: str
    sites: SiteList
    metadata_schema: dict[str, Any]
    webhook_url: str | None = None


class Collector(ABC):
    name: str = "base"

    @abstractmethod
    def submit(self, site: Site, run: RunContext) -> SubmitResult:
        """Start collection for one site. Must return quickly (Lambda-safe)."""

    def collect(self, site: Site, run: RunContext) -> Iterable[Page]:
        """Synchronous collection. Only for short jobs or long-running containers."""
        raise NotImplementedError(f"{self.name} does not support synchronous collection")
