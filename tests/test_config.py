from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from crawl2rag.config import Schedule, SiteList, is_due, load_sites
from tests.conftest import ROOT


def _site(**over):
    base = {"id": "example", "name": "Example", "url": "https://example.com/", "category": "docs",
            "priority": "P0", "collector": "firecrawl"}
    return {**base, **over}


def test_example_configs_validate():
    assert len(load_sites(ROOT / "config/sites.example.yaml").sites) == 5
    pharma = load_sites(ROOT / "examples/pharma/sites.yaml")
    assert len(pharma.sites) > 100


def test_defaults_apply():
    sl = SiteList.model_validate({"defaults": {"limit": 50}, "sites": [_site()]})
    site = sl.sites[0]
    assert sl.limit(site) == 50 and sl.max_depth(site) == 2 and sl.schedule(site) is Schedule.WEEKLY


@pytest.mark.parametrize("bad", [
    {"id": "Bad_ID"},
    {"url": "ftp://example.com/"},
    {"url": "example.com"},
    {"priority": "P9"},
    {"collector": "scrapy"},
    {"schedule": "hourly"},
    {"include_paths": ["("]},
    {"include_paths": ["docs/(?!old).*"]},  # look-around: not supported by Firecrawl (RE2)
    {"region_group": "cn"},  # cn + firecrawl
    {"unknown_field": 1},
])
def test_invalid_site_rejected(bad):
    with pytest.raises(ValidationError):
        SiteList.model_validate({"sites": [_site(**bad)]})


def test_cn_with_crawl4ai_ok():
    SiteList.model_validate({"sites": [_site(region_group="cn", collector="crawl4ai")]})


def test_duplicates_rejected():
    with pytest.raises(ValidationError, match="duplicate site id"):
        SiteList.model_validate({"sites": [_site(), _site(url="https://example.org/")]})
    with pytest.raises(ValidationError, match="duplicate site url"):
        SiteList.model_validate({"sites": [_site(), _site(id="other", url="https://EXAMPLE.com")]})


def test_is_due_spreads_weekly_and_monthly():
    start = date(2026, 1, 1)
    days = [start + timedelta(days=i) for i in range(56)]
    weekly = [d for d in days if is_due("example", Schedule.WEEKLY, d)]
    assert len(weekly) == 8 and len({d.weekday() for d in weekly}) == 1
    monthly = [d for d in days if is_due("example", Schedule.MONTHLY, d)]
    assert len(monthly) == 2 and monthly[0].day == monthly[1].day
    assert all(is_due("example", Schedule.DAILY, d) for d in days)


def test_static_metadata_cannot_set_pipeline_attributes():
    from crawl2rag.config import Site
    base = {"id": "x-site", "name": "X", "url": "https://x.example/", "category": "c", "priority": "P1",
            "collector": "firecrawl"}
    Site(**base, static_metadata={"agency": "X"})
    with pytest.raises(ValueError, match="status"):
        Site(**base, static_metadata={"agency": "X", "status": "current"})
