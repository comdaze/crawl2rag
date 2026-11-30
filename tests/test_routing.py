from datetime import date

from crawl2rag.config import CollectorType, load_sites
from crawl2rag.handlers.scheduler import due_messages
from crawl2rag.routing import route
from tests.conftest import ROOT


def test_routes_for_example_sites(sites):
    routes = {s.id: route(s) for s in sites.sites}
    assert routes["example-docs"].collector is CollectorType.FIRECRAWL
    assert routes["example-cn"].collector is CollectorType.CRAWL4AI
    assert routes["example-api"].collector is CollectorType.API
    assert routes["example-paywalled"].skipped


def test_pharma_mapping():
    by_host = {s.host: s for s in load_sites(ROOT / "examples/pharma/sites.yaml").sites}
    for host in ["www.ecfr.gov", "pubmed.ncbi.nlm.nih.gov", "clinicaltrials.gov", "www.uniprot.org", "www.rcsb.org"]:
        assert route(by_host[host]).collector is CollectorType.API, host
    for host in ["www.nmpa.gov.cn", "www.cde.org.cn", "www.chp.org.cn", "www.nifdc.org.cn", "www.nim.ac.cn"]:
        assert route(by_host[host]).collector is CollectorType.CRAWL4AI, host
        assert by_host[host].region_group.value == "cn"
    for host in ["pheur.edqm.eu", "www.pharmacopoeia.com", "www.iso.org"]:
        assert route(by_host[host]).skipped, host
    assert route(by_host["www.fda.gov"]).collector is CollectorType.FIRECRAWL


def test_scheduler_skips_licensed_and_respects_force(sites):
    msgs = due_messages(sites, date(2026, 1, 1), "run-1", force=True)
    ids = {m["site_id"] for m in msgs}
    assert "example-paywalled" not in ids
    assert ids == {"example-docs", "example-news", "example-cn", "example-api"}
    assert all(m["run_id"] == "run-1" for m in msgs)
    only = due_messages(sites, date(2026, 1, 1), "run-2", site_ids=["example-docs"])
    assert [m["site_id"] for m in only] == ["example-docs"]  # daily schedule
