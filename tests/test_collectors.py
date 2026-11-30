from botocore.exceptions import ClientError
import pytest

from crawl2rag.collectors.base import RunContext
from crawl2rag.collectors.crawl4ai import Crawl4AICollector, in_scope
from crawl2rag.collectors.firecrawl import build_crawl_request, parse_webhook
from crawl2rag.evaluate import CURRENT_ONLY, evaluate, load_golden
from crawl2rag.handlers.ingest import IngestionBusy, start_ingestion
from tests.conftest import ROOT


def test_firecrawl_crawl_request(sites, schema):
    run = RunContext("r1", sites, schema)
    body = build_crawl_request(sites.get("example-docs"), run, "https://hook.example.com/")
    assert body["url"] == "https://example.com/docs/"
    assert body["includePaths"] == ["docs/.*"] and body["excludePaths"] == ["docs/archive/.*"]
    assert body["maxDiscoveryDepth"] == 3 and body["limit"] == 200
    assert body["webhook"]["metadata"] == {"site_id": "example-docs", "run_id": "r1"}
    assert set(body["webhook"]["events"]) == {"started", "page", "completed"}
    types = [f["type"] for f in body["scrapeOptions"]["formats"]]
    assert types == ["markdown", "changeTracking", "json"]
    assert "source_url" not in body["scrapeOptions"]["formats"][2]["schema"]["properties"]
    no_extract = build_crawl_request(sites.get("example-news"), run, "https://hook.example.com/", extract=False)
    assert "includePaths" not in no_extract and len(no_extract["scrapeOptions"]["formats"]) == 2


def test_parse_webhook_skips_http_errors():
    event = parse_webhook({"success": True, "type": "crawl.page", "id": "j", "metadata": {"site_id": "s"},
                           "data": [{"markdown": "x", "metadata": {"sourceURL": "https://example.com/404",
                                                                   "statusCode": 404}}]})
    assert event.pages == []


def test_crawl4ai_scope(sites):
    site = sites.get("example-cn").model_copy(update={"url": "https://example.cn/docs/", "exclude_paths": ["old"]})
    assert in_scope("https://example.cn/docs/a", site)
    assert not in_scope("https://example.cn/other", site)
    assert not in_scope("https://other.example.cn/docs/a", site)
    assert not in_scope("https://example.cn/docs/old/a", site)


def test_crawl4ai_submit_without_fargate_is_skipped(sites, schema):
    result = Crawl4AICollector().submit(sites.get("example-cn"), RunContext("r", sites, schema))
    assert result.status == "skipped"


class FakeAgent:
    def __init__(self, running=False, conflict=False):
        self.running, self.conflict, self.started = running, conflict, 0

    def list_ingestion_jobs(self, **_):
        return {"ingestionJobSummaries": [{"ingestionJobId": "j0", "status": "IN_PROGRESS"}] if self.running else []}

    def start_ingestion_job(self, **_):
        if self.conflict:
            raise ClientError({"Error": {"Code": "ConflictException", "Message": "busy"}}, "StartIngestionJob")
        self.started += 1
        return {"ingestionJob": {"ingestionJobId": "j1", "status": "STARTING"}}


def test_ingest_debounce_guard():
    assert start_ingestion(FakeAgent(), "kb", "ds") == "j1"
    for agent in (FakeAgent(running=True), FakeAgent(conflict=True)):
        with pytest.raises(IngestionBusy):
            start_ingestion(agent, "kb", "ds")


def test_evaluate_hit_rate_and_mrr():
    golden = load_golden(ROOT / "eval/golden.example.json")
    seen_filters = []

    def retrieve(question, k, flt):
        seen_filters.append(flt)
        if "rotate" in question:
            return [{"metadata": {"source_url": "https://example.com/other"}, "score": 0.5},
                    {"metadata": {"source_url": "https://example.com/docs/keys/"}, "score": 0.4}]
        if "regions" in question:
            return [{"metadata": {"source_url": "https://example.com/docs/regions"}, "score": 0.9}]
        return []

    report = evaluate(golden, retrieve, k=5, current_only=True)
    assert report.hit_rate == pytest.approx(2 / 3)
    assert report.mrr == pytest.approx((0.5 + 1.0 + 0) / 3)
    assert seen_filters[0] == CURRENT_ONLY
    assert seen_filters[1] == {"andAll": [CURRENT_ONLY, CURRENT_ONLY]}
    assert "missed (1)" in report.render()


def test_bedrock_retriever_uses_managed_search_by_default():
    from crawl2rag.evaluate import bedrock_retriever
    seen = {}

    class FakeRuntime:
        def retrieve(self, **kwargs):
            seen.update(kwargs)
            return {"retrievalResults": []}

    bedrock_retriever("kb", FakeRuntime())("q", 3, CURRENT_ONLY)
    assert seen["retrievalConfiguration"] == {"managedSearchConfiguration": {"numberOfResults": 3, "filter": CURRENT_ONLY}}
    bedrock_retriever("kb", FakeRuntime(), managed=False)("q", 3, None)
    assert "vectorSearchConfiguration" in seen["retrievalConfiguration"]
