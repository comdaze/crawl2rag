"""Official-API collector. STUB.

Sites with official APIs (eCFR, PubMed, PubChem, ClinicalTrials.gov, DailyMed,
UniProt, RCSB PDB, openFDA) should be loaded from those APIs, not crawled: the data
is structured, versioned by the provider, and the terms of use usually prefer it.

TODO: one small adapter per API that yields `Page` objects (Markdown rendering of a
record + extracted metadata), then reuse RawWriter. Starting points:
  eCFR               https://www.ecfr.gov/developers/documentation/api/v1
  PubMed (E-utils)   https://www.ncbi.nlm.nih.gov/books/NBK25501/
  PubChem PUG-REST   https://pubchem.ncbi.nlm.nih.gov/docs/pug-rest
  ClinicalTrials.gov https://clinicaltrials.gov/data-api/api
  DailyMed           https://dailymed.nlm.nih.gov/dailymed/app-support-web-services.cfm
  UniProt REST       https://www.uniprot.org/help/api
  RCSB PDB           https://data.rcsb.org/
  openFDA            https://open.fda.gov/apis/
"""

from __future__ import annotations

from crawl2rag.collectors.base import Collector, RunContext, SubmitResult
from crawl2rag.config import Site


class ApiCollector(Collector):
    name = "api"

    def submit(self, site: Site, run: RunContext) -> SubmitResult:
        # Not an error: returning "skipped" keeps stub sites out of the DLQ.
        return SubmitResult("skipped", detail=f"api collector not implemented yet for {site.id}")
