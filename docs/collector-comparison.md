# Collector comparison: Crawl4AI vs Firecrawl (smoke sites)

English | [简体中文](collector-comparison.zh-CN.md)

Background: Firecrawl SaaS cannot be used for this customer, so Crawl4AI becomes the main collector. This document compares the output quality of the two on the 2 public pages of the smoke test (`examples/smoke/sites.yaml`).

## Method

- **Firecrawl**: reuses the output already stored in `raw/` by the smoke test (no new crawl, no credits spent). Settings were the defaults at the time: `onlyMainContent: true`, markdown + changeTracking + JSON extraction.
- **Crawl4AI**: crawls the same sites locally with the repository's collector (`crawl2rag.collectors.crawl4ai`, crawl4ai==0.9.2, the same version and settings as the Fargate image), `max_depth: 1`, `limit: 5`. Output is written locally only; `kb/` and the knowledge base are not touched.
- **Metadata**: Crawl4AI pages go through `crawl2rag.extract`, which calls Bedrock (Amazon Nova Lite, US cross-Region inference profile `us.amazon.nova-lite-v1:0`) with the same `metadata_schema` as Firecrawl. Both are compared with a hand-checked truth (`examples/smoke/compare_truth.json`).
- **Metrics** (`crawl2rag.quality`):
  - noise: total characters, navigation/boilerplate lines ("Skip to", cookies, feedback forms, Home/Menu links and so on), share of link-only lines;
  - structure: number of headings, list items and tables;
  - completeness: 3 sentences picked from each page's body, checked for presence;
  - metadata: agency, title, doc_number, version, publish_date, doc_status and topics compared field by field;
  - time per page and peak memory (for Crawl4AI, the peak RSS of the Python process plus its Chromium children; Firecrawl is SaaS, so its time is taken from crawl.started to the page write in the webhook logs, and its memory cannot be measured).

Reproduce:

```bash
pip install -e ".[dev,crawl4ai]" && python -m playwright install chromium
python scripts/compare_collectors.py --download --extract-model us.amazon.nova-lite-v1:0
# results in .compare/results.md and .compare/results.json (git-ignored)
```

## Results

### ICH Guidelines (`https://www.ich.org/page/ich-guidelines`)

| Metric | Firecrawl | Crawl4AI (untuned) | Crawl4AI (tuned) |
|---|---|---|---|
| Total characters | 445 | 367 | 2101 |
| Non-empty lines | 6 | 5 | 15 |
| Navigation/boilerplate lines | 4 | 5 | 0 |
| Link-only lines % | 16.7 | 0.0 | 0.0 |
| Headings / list items / tables | 2 / 0 / 0 | 1 / 0 / 0 | 5 / 0 / 0 |
| Key sentences found | **0/3** | **0/3** | **3/3** |
| Metadata fields matching | 5/7 | — | 7/7 |
| Time per page (s) | 9.6 | 5.2 | 9.3–9.7 |
| Peak memory (MB) | n/a | 538 | 807–843 |

ICH is an Angular single-page application whose content appears only after JavaScript runs. Firecrawl and untuned Crawl4AI both got only the cookie notice and none of the content. Tuned (waiting for `article.page h1`, taking only `article.page`), the content and the headings of all four categories are complete, with no navigation or cookie text.

| Metadata field | Truth | Firecrawl | Crawl4AI + Nova Lite |
|---|---|---|---|
| agency | ICH | ✅ ICH | ✅ ICH |
| title | ICH Guidelines | ✅ | ✅ |
| doc_number | not stated | ✅ empty | ✅ empty |
| version | not stated | ✅ empty | ✅ empty |
| publish_date | not stated | ✅ empty | ✅ empty |
| doc_status | not stated (overview page) | ❌ final | ✅ empty |
| topics | quality, safety, efficacy, multidisciplinary | ❌ empty | ✅ the four categories |

### FDA Data Integrity Q&A (`https://www.fda.gov/regulatory-information/search-fda-guidance-documents/data-integrity-and-compliance-drug-cgmp-questions-and-answers`)

| Metric | Firecrawl | Crawl4AI (untuned) | Crawl4AI (tuned) |
|---|---|---|---|
| Total characters | 6343 | 2895 | 2259 |
| Non-empty lines | 118 | 22 | 24 |
| Navigation/boilerplate lines | 18 | 8 | 3 |
| Link-only lines % | 9.3 | 36.4 | 16.7 |
| Headings / list items / tables | 5 / 10 / 0 | 1 / 8 / 0 | 2 / 1 / 0 |
| Key sentences found | 3/3 | 3/3 | 3/3 |
| Metadata fields matching | 6/7 | — | 7/7 |
| Time per page (s) | 8.7 | 4.9 | 4.8–5.4 |
| Peak memory (MB) | n/a | 834 | 823–884 |

Firecrawl's output starts with 4 "Skip to …" links, a breadcrumb and the "In this section" navigation, and ends with the comment form and "Success / Error / Was this page helpful?". Most of its extra headings and list items are this navigation and form ("Success" and "Error" count as headings too), not content structure. Tuned Crawl4AI keeps only `article#main-content` (without `aside` and `form`): the title, "December 2018", "Final Level 1 Guidance", the docket number and the body are all there; the remaining link-only lines are "download the final guidance", "Federal Register notice" and the docket link, which are useful links. It still keeps the "Submit Comments" paragraph with the mailing address (3 boilerplate lines).

| Metadata field | Truth | Firecrawl | Crawl4AI + Nova Lite |
|---|---|---|---|
| agency | FDA | ✅ Food and Drug Administration | ✅ Food and Drug Administration |
| title | Data Integrity and Compliance With Drug CGMP: Questions and Answers | ✅ | ✅ (with a " \| FDA" suffix) |
| doc_number | FDA-2018-D-3984 | ✅ | ✅ |
| version | not stated | ✅ empty | ✅ empty (after the rule below) |
| publish_date | 2018-12 | ❌ empty | ✅ 2018-12-13 |
| doc_status | final | ✅ final | ✅ final |
| topics | data integrity, CGMP, pharmaceutical quality | ✅ | ✅ |

## Conclusions

- **Tuned Crawl4AI is cleaner on both sites**: on ICH it is the only one that got the content; on FDA it is just as complete, noise lines drop from 18 to 3, and the total length is about a third of Firecrawl's.
- **The gap comes mostly from per-site tuning, not from the tool**: untuned Crawl4AI fails on ICH just like Firecrawl, and has more link-only lines on FDA. Firecrawl has options such as `waitFor` and `includeTags` too; it was not tuned and rerun here, to spend no credits, so this is not Firecrawl at its best.
- **Metadata**: Nova Lite with the same schema scores 7/7 on both pages; Firecrawl scores 5/7 and 6/7. Problems fixed along the way:
  - a date in an image URL (`/files/2019-05/x.png`) was taken as the publish date → images are replaced by their alt text before extraction;
  - the model filled empty fields with "N/A" → placeholder values are dropped;
  - the model put "Final Guidance" into version → a version without a digit is dropped (revision labels usually carry one, such as R2 or Rev. 1);
  - prompt additions: version holds only the revision label; doc_status and dates are filled only when the page states them. The same prompt is used for Firecrawl (effective after a redeploy).
- **Resources**: locally, Crawl4AI takes about 5–10 seconds per page with a peak of about 0.8–0.9 GB (Chromium). The Fargate task's default of 2 vCPU / 4 GB is enough for one crawl at a time.

## Bedrock cost (this comparison)

3 full runs plus 1 availability test used about 8.5k input tokens and 0.5k output tokens in total. At about $0.06 per million input tokens and $0.24 per million output tokens for Nova Lite, that is about **$0.0006**. Each page takes about 1.3k input and 80 output tokens, about $0.0001 per page.

## Recommended settings

```yaml
sites:
  - id: ich-guidelines
    collector: crawl4ai
    crawl4ai:
      wait_for: "css:article.page h1"   # Angular: wait for the content to render
      target_elements: ["article.page"] # content only, without navigation and the cookie notice
      markdown: raw                     # already scoped, no pruning
  - id: fda-data-integrity
    collector: crawl4ai
    crawl4ai:
      target_elements: ["article#main-content"]
      excluded_selector: "aside, form"
      markdown: raw
```

- `target_elements` only limits what becomes Markdown; deep crawling still follows links elsewhere on the page (`css_selector` cuts the links too, so do not use it).
- Use `markdown: raw` once `target_elements` scopes the page: on FDA, pruning (fit) removes the title and docket lines.
- `remove_overlay_elements` is off by default: on fda.gov it removes the content too. Exclude the cookie notice with `target_elements`.
- Metadata extraction: deploy Fargate with `-c extract_model_id=us.amazon.nova-lite-v1:0` (the container gets `EXTRACT_MODEL_ID`, and the task role gets `bedrock:InvokeModel` on that model only); locally, use `--extract-model` with the CLI. The lifecycle `status` is still decided by the pipeline; the status a page states about itself goes into `doc_status`.

## Switching to collector=crawl4ai

The smoke sites now use `collector: crawl4ai` (Fargate, image built by CodeBuild, `-c collector_image=ecr`), verified end to end: scheduler → Fargate task → `raw/` → process → `kb/` (the old Firecrawl versions moved to `archive/`) → incremental sync (2 added, 2 deleted) → Retrieve returns only the new Crawl4AI versions, with no navigation lines in the results.

Still to keep in mind:

1. **No change detection**: Crawl4AI has no equivalent of Firecrawl's changeTracking, so every crawl rewrites `raw/`. `process` skips unchanged pages by content hash, so the knowledge base embeds nothing twice, but each page costs one more S3 write and one Lambda invocation per crawl.
2. **Each site needs its own selectors**: untuned, ICH yields no content. Before adding a site, run `scripts/compare_collectors.py` or a dry run locally and check the output. Site settings are baked into the image, so rebuild the image after changing them.
3. **FDA comment section**: the "Submit Comments" paragraph at the bottom of FDA guidance pages (how to comment, mailing address) is still in the content. It sits under the same `div.inset-column` class as the docket number; removing it needs a more precise selector, not done yet.
4. **Title suffix**: the extracted FDA title carries " | FDA" (from the page `<title>`). Retrieval is not affected; the site suffix could be stripped after extraction if needed.
5. **China Regions**: if the final deployment is in a China Region, there is no Bedrock there, so LLM extraction needs another available model service; collection itself is not affected.
