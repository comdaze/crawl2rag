import pytest

from crawl2rag import quality
from crawl2rag.collectors.crawl4ai import Crawl4AICollector
from crawl2rag.config import SiteList
from crawl2rag.extract import TOOL_NAME, BedrockExtractor


def test_noise_and_structure():
    md = "\n".join([
        "- [Skip to main content](https://example.com/#main)",
        "1. [Home](https://example.com/)",
        "# Title",
        "Body text with a [link](https://example.com/a) inside.",
        "- item one",
        "| a | b |",
        "|---|---|",
        "| 1 | 2 |",
        "Was this page helpful?",
    ])
    n = quality.noise(md)
    assert n["boilerplate_lines"] == 3 and n["lines"] == 9
    assert n["link_only_pct"] == pytest.approx(22.2)
    assert quality.structure(md) == {"headings": 1, "list_items": 3, "tables": 1}


def test_completeness_normalizes_quotes_and_links():
    md = "The agency issued \u2018\u2018Guide\u2019\u2019 at [example](https://example.com) today."
    out = quality.completeness(md, ["issued ''Guide'' at example today.", "missing sentence"])
    assert out["found"] == 1 and out["missing"] == ["missing sentence"]


def test_metadata_score():
    truth = {"agency": ["FDA", "Food and Drug Administration"], "title": "Example Guidance", "doc_number": "X-1",
             "version": None, "publish_date": "2018-12", "doc_status": "final", "topics": ["data integrity", "cgmp"]}
    good = {"agency": "U.S. Food and Drug Administration", "title": "Example Guidance for Industry", "doc_number": "x-1",
            "publish_date": 20181213, "doc_status": "final", "topics": ["Data integrity", "CGMP"]}
    assert quality.metadata_score(good, truth)["matched"] == 7
    bad = {"version": "1", "publish_date": "2019-01-01", "doc_status": "draft", "topics": ["other"]}
    assert quality.metadata_score(bad, truth)["matched"] == 0


class FakeRuntime:
    def __init__(self, tool_input=None, fail=False):
        self.tool_input, self.fail, self.request = tool_input, fail, None

    def converse(self, **kwargs):
        self.request = kwargs
        if self.fail:
            raise RuntimeError("throttled")
        return {"output": {"message": {"content": [{"toolUse": {"toolUseId": "t", "name": TOOL_NAME,
                                                                  "input": self.tool_input}}]}},
                "usage": {"inputTokens": 100, "outputTokens": 20}}


def test_extractor_request_and_cleaning(schema):
    rt = FakeRuntime({"title": " Doc ", "doc_status": "draft", "status": "current", "source_url": "x",
                      "topics": ["a", "", 3], "unknown": "y"})
    ex = BedrockExtractor(rt, "model-id", schema)
    out = ex.extract("https://example.com/a", "Doc", "# Doc\n" + "x" * 50_000)
    assert out == {"title": "Doc", "doc_status": "draft", "topics": ["a", "3"]}  # no status/source_url/unknown
    req = rt.request
    assert req["inferenceConfig"]["maxTokens"] == 800
    assert req["toolConfig"]["toolChoice"] == {"tool": {"name": TOOL_NAME}}
    props = req["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]["properties"]
    assert "status" not in props and "doc_status" in props
    assert len(req["messages"][0]["content"][0]["text"]) < 25_000  # page truncated
    assert ex.usage.calls == 1 and ex.usage.input_tokens == 100


def test_extractor_failure_is_soft(schema):
    ex = BedrockExtractor(FakeRuntime(fail=True), "model-id", schema)
    assert ex.extract("https://example.com/a", "", "x") == {}
    assert ex.usage.errors and ex.usage.calls == 0


def test_crawl4ai_site_options():
    sl = SiteList.model_validate({"sites": [{
        "id": "example", "name": "E", "url": "https://example.com/", "category": "c", "priority": "P0",
        "collector": "crawl4ai", "crawl4ai": {"target_elements": ["article"], "wait_for": "css:article h1",
                                               "excluded_selector": "aside", "markdown": "raw"}}]})
    kwargs = Crawl4AICollector.run_config_kwargs(sl.sites[0])
    assert kwargs == {"remove_overlay_elements": False, "delay_before_return_html": 0.5,
                      "target_elements": ["article"], "excluded_selector": "aside", "wait_for": "css:article h1"}
    with pytest.raises(ValueError):
        SiteList.model_validate({"sites": [{**sl.sites[0].model_dump(mode="json"), "crawl4ai": {"markdown": "html"}}]})


def test_extractor_drops_placeholders_and_image_urls(schema):
    from crawl2rag.extract import prepare

    assert prepare("![Quality](https://example.com/files/2019-05/q.png) text") == "Quality text"
    ex = BedrockExtractor(FakeRuntime({"version": "N/A", "doc_number": " none ", "topics": ["unknown", "GMP"]}),
                          "model-id", schema)
    assert ex.extract("https://example.com/a", "", "x") == {"topics": ["GMP"]}
    for version, kept in [("Final Guidance", False), ("R2", True), ("Rev. 1", True)]:
        out = BedrockExtractor(FakeRuntime({"version": version}), "m", schema).extract("u", "", "x")
        assert ("version" in out) is kept
