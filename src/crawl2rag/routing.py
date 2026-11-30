"""Decide which collector handles a site, or whether it is skipped."""

from __future__ import annotations

from dataclasses import dataclass

from crawl2rag.config import Access, CollectorType, RegionGroup, Site


@dataclass(frozen=True)
class Route:
    collector: CollectorType | None  # None means "do not collect"
    reason: str

    @property
    def skipped(self) -> bool:
        return self.collector is None


def route(site: Site) -> Route:
    """Routing rules, in order:

    1. access=licensed      -> skip. Login or paywalled content is never crawled.
    2. region_group=cn      -> crawl4ai (self-hosted in a China region) or api.
       (config validation already rejects cn + firecrawl.)
    3. otherwise            -> the configured collector.
    """
    if site.access is Access.LICENSED:
        return Route(None, "licensed content: not crawled, add it via a licensed feed")
    if site.region_group is RegionGroup.CN:
        return Route(site.collector, "cn region group: self-hosted collector")
    return Route(site.collector, "configured collector")
