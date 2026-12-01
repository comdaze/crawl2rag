"""Site list schema and loader.

The site list is plain YAML validated by pydantic, so a typo fails at deploy time
(the CDK app loads it) instead of at 02:00 inside a Lambda.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SITE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


class Priority(StrEnum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"


class CollectorType(StrEnum):
    FIRECRAWL = "firecrawl"
    CRAWL4AI = "crawl4ai"
    API = "api"


class Schedule(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


class RegionGroup(StrEnum):
    GLOBAL = "global"
    CN = "cn"


class Access(StrEnum):
    PUBLIC = "public"
    LICENSED = "licensed"


class Defaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_depth: int = Field(2, ge=0, le=10)
    limit: int = Field(200, ge=1, le=10_000)
    schedule: Schedule = Schedule.WEEKLY


class Crawl4AIOptions(BaseModel):
    """Per-site page handling for the Crawl4AI collector (ignored by Firecrawl).

    target_elements    CSS selectors whose content becomes the Markdown. Unlike
                       css_selector, links elsewhere on the page are still followed.
    excluded_selector  CSS selector removed before Markdown generation (comma list).
    wait_for           Crawl4AI wait condition, for example "css:article.page h1", for
                       pages that render their content with JavaScript.
    markdown           "fit" (pruned) or "raw".
    """

    model_config = ConfigDict(extra="forbid")

    target_elements: list[str] = Field(default_factory=list)
    excluded_selector: str | None = None
    wait_for: str | None = None
    # Off by default: on fda.gov it removed the main content. Prefer target_elements.
    remove_overlay_elements: bool = False
    delay_before_return_html: float = Field(0.5, ge=0, le=30)
    # fit = PruningContentFilter output (good for whole pages); raw = unpruned Markdown,
    # better when target_elements already scoped the page (pruning then drops titles).
    markdown: Literal["fit", "raw"] = "fit"


# Attributes the pipeline sets on every document. The site list must not set them through
# static_metadata, or a curated value would masquerade as pipeline state (status, access).
PIPELINE_ATTRIBUTES = frozenset({
    "title", "source_url", "crawl_date", "access", "site_id", "category", "priority", "region_group",
    "collector", "change_status", "job_id", "status", "content_hash", "kb_version", "doc_key",
})


class Site(BaseModel):
    model_config = ConfigDict(extra="forbid", use_enum_values=False)

    id: str
    name: str = Field(min_length=1)
    url: str
    category: str = Field(min_length=1)
    priority: Priority
    collector: CollectorType
    include_paths: list[str] = Field(default_factory=list)
    exclude_paths: list[str] = Field(default_factory=list)
    max_depth: int | None = Field(None, ge=0, le=10)
    limit: int | None = Field(None, ge=1, le=10_000)
    schedule: Schedule | None = None
    region_group: RegionGroup = RegionGroup.GLOBAL
    access: Access = Access.PUBLIC
    # Fixed attributes copied into every document's sidecar (for example agency, region).
    static_metadata: dict[str, str] = Field(default_factory=dict)
    crawl4ai: Crawl4AIOptions = Field(default_factory=Crawl4AIOptions)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        if not _SITE_ID.match(value):
            raise ValueError("id must be 2-63 chars of lowercase letters, digits and '-'")
        return value

    @field_validator("static_metadata")
    @classmethod
    def _check_static_metadata(cls, value: dict[str, str]) -> dict[str, str]:
        reserved = sorted(PIPELINE_ATTRIBUTES & set(value))
        if reserved:
            raise ValueError(f"static_metadata must not set pipeline attributes: {', '.join(reserved)}")
        return value

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("url must be an absolute http(s) URL")
        return value

    @field_validator("include_paths", "exclude_paths")
    @classmethod
    def _check_patterns(cls, value: list[str]) -> list[str]:
        # Firecrawl uses Rust regex (RE2 style). Python's re is a superset, so this
        # catches syntax errors but not look-around; keep patterns simple.
        for pattern in value:
            if "(?=" in pattern or "(?!" in pattern or "(?<" in pattern:
                raise ValueError(f"look-around is not supported by Firecrawl: {pattern!r}")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid regex {pattern!r}: {exc}") from exc
        return value

    @model_validator(mode="after")
    def _check_region(self) -> Site:
        if self.region_group is RegionGroup.CN and self.collector is CollectorType.FIRECRAWL:
            raise ValueError(
                f"site {self.id}: region_group=cn must use collector crawl4ai or api "
                "(the Firecrawl SaaS runs outside China)"
            )
        return self

    @property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").lower()


class SiteList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    defaults: Defaults = Field(default_factory=Defaults)
    sites: list[Site]

    @model_validator(mode="after")
    def _unique(self) -> SiteList:
        seen_ids: set[str] = set()
        seen_urls: set[str] = set()
        for site in self.sites:
            if site.id in seen_ids:
                raise ValueError(f"duplicate site id: {site.id}")
            normalized = site.url.rstrip("/").lower()
            if normalized in seen_urls:
                raise ValueError(f"duplicate site url: {site.url}")
            seen_ids.add(site.id)
            seen_urls.add(normalized)
        return self

    def get(self, site_id: str) -> Site | None:
        return next((s for s in self.sites if s.id == site_id), None)

    # Effective per-site settings, falling back to defaults.
    def max_depth(self, site: Site) -> int:
        return self.defaults.max_depth if site.max_depth is None else site.max_depth

    def limit(self, site: Site) -> int:
        return self.defaults.limit if site.limit is None else site.limit

    def schedule(self, site: Site) -> Schedule:
        return site.schedule or self.defaults.schedule


def load_sites(path: str | Path) -> SiteList:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return SiteList.model_validate(data)


@lru_cache(maxsize=4)
def load_sites_cached(path: str) -> SiteList:
    """Cached loader for Lambda warm starts."""
    return load_sites(path)


def _stable_bucket(site_id: str, modulo: int) -> int:
    digest = hashlib.sha256(site_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % modulo


def is_due(site_id: str, schedule: Schedule, today: date) -> bool:
    """Stateless schedule check for a scheduler that runs once a day.

    Weekly and monthly sites are spread over the week/month by a hash of the site id,
    so one daily run never submits every site at once.
    """
    if schedule is Schedule.DAILY:
        return True
    if schedule is Schedule.WEEKLY:
        return today.weekday() == _stable_bucket(site_id, 7)
    return today.day == 1 + _stable_bucket(site_id, 28)


def load_metadata_schema(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))
