# crawl2rag

English | [简体中文](README.zh-CN.md)

A general-purpose pipeline that turns a set of websites into a **versioned RAG knowledge base** on AWS. Everything is driven by configuration (a site list and a metadata schema) and nothing is tied to one industry; `examples/pharma/` is only the first example configuration.

Flow: site list → collector (Firecrawl SaaS or self-hosted Crawl4AI) → S3 (Markdown plus a Bedrock `.metadata.json` sidecar, raw files versioned) → version and metadata processing → Amazon Bedrock Knowledge Base (S3 data source) → retrieval with metadata filters.

## Demo

![crawl2rag retrieval demo](docs/demo.gif)

## Architecture

![crawl2rag architecture](docs/architecture.png)

1. EventBridge Scheduler invokes the scheduler Lambda every day at 02:00. It reads the site list, picks the sites that are due, and sends one message per site to the sites queue (failures go to a DLQ).
2. The submit Lambda routes each site to its collector: Firecrawl sites call `/v2/crawl` with a webhook (sites with `max_depth: 0` use the synchronous `/v2/scrape` and write straight to `raw/`); crawl4ai sites start a Fargate task with `ecs:RunTask`; `api` sites are a stub for now.
3. Firecrawl posts every page to an API Gateway HTTP API. The webhook Lambda verifies `X-Firecrawl-Signature` and writes the Markdown and its sidecar to `raw/`. Crawl4AI tasks write to `raw/` directly.
4. A new `.md` under `raw/` triggers the process Lambda. It deduplicates by content hash and moves versions: the current version goes to `kb/`, older versions move to `archive/`, version records go to DynamoDB, and status changes are published to SNS.
5. process sends a message to the ingest queue. The ingest Lambda collects messages in a 5-minute batch window and calls `StartIngestionJob` once, and the knowledge base syncs `kb/` incrementally.
6. Consumers (applications, agents or Amazon Quick) call Retrieve and filter on metadata.

Design notes:

- **Every Lambda is short-lived** and never polls crawl progress (the 15-minute limit). Firecrawl pushes pages through the webhook; Crawl4AI and large backfills run on Fargate.
- **Only changed content is embedded again.** The webhook first skips pages that Firecrawl `changeTracking` reports as `same`; `process` then compares the SHA-256 of the normalized text with the current version and skips unchanged pages.
- **Version model**: a DynamoDB `versions` table (`doc_key` + `version`) with status `draft | current | withdrawn | superseded` and `supersedes` / `superseded_by` / `archived_key`. **`kb/` holds only the current version of each document**: when an older version becomes superseded or withdrawn, it moves with its sidecar to `archive/<doc_key>/vNNNN/`, and the next incremental sync deletes its chunks (verified on a real sync). Consumers that cannot filter on metadata (for example AWS Quick) therefore see only current content. The lifecycle status is decided by the pipeline alone; the status a document states about itself, as extracted by the LLM, is stored separately as `doc_status`.
- **Commit order**: S3 is written first (the new version, then the old version copied to archive/ and deleted from kb/), and the conditional DynamoDB transaction comes last. A retry after a failure part way redoes the work idempotently.
- **Ingestion debounce**: each change sends one small message to the ingest queue; the ingest Lambda merges them in a 5-minute batch window, so one crawl triggers one `StartIngestionJob`. If a job is already running, the batch fails and is retried after the visibility timeout.

## Document lifecycle and versions

Every page collected becomes a document (`doc_key` = site id + a slug of the normalized URL), and every content change becomes a new version. `process` decides the transitions (`src/crawl2rag/versioning.py`):

| What happened | Result | Change log event |
|---|---|---|
| A page is collected for the first time | v1, `current` | `created` |
| The normalized text did not change (SHA-256) | nothing; no new version, no new embedding | — |
| The text changed | new version `current`; the old one becomes `superseded` and moves to `archive/` | `updated` |
| The page disappeared (Firecrawl reports `removed`), or its site left the site list / became licensed (`reconcile.py --apply`) | `withdrawn`, moved to `archive/` | `withdrawn` |
| A withdrawn page comes back | new version `current` | `reappeared` |

Where it is stored:

- **`versions` table** (DynamoDB): one item per version with status, content hash, crawl date, source URL, `supersedes` / `superseded_by`, `archived_key`, and when and why it was created and retired (`created_at`, `reason`, `status_changed_at`, `retire_reason`), plus title and collector.
- **Change log table** (DynamoDB, partition key = UTC day): one append-only item per event, written in the same transaction as the version change. A version item is updated in place when it is retired; the change log keeps every event.
- **S3**: `kb/` holds only the current version of each document (the knowledge base data source), `archive/` every older version with its sidecar; the bucket is versioned.
- **Knowledge base**: every chunk carries `status`, `kb_version` and `doc_key` metadata.
- **SNS**: one message per status change, with `status`, `site_id` and `priority` attributes for subscription filters.

How to see it:

- **Search page, Document lifecycle tab** (`web/search/`, see below): documents per status, changes of the last 7 / 30 / 90 days filtered by site and event, and a table per site.
- **Version history** (from a search result or a change): the timeline of every version with when and why it was created, superseded or withdrawn, and a line diff between any two versions, read from `kb/` and `archive/`.

Versions written before the change log existed have no times or reasons. `python scripts/backfill_lifecycle.py --apply` fills them in from the S3 version history of their `kb/` and `archive/` objects and writes their change log items; why an old version was withdrawn was never stored, so it shows as "not recorded". Versions whose archive copy was deleted (`reconcile.py --delete`) keep their history, but their text cannot be compared.

## Collector routing

| Condition (checked in order) | Collector | Notes |
|---|---|---|
| `access: licensed` | not collected | Content behind a login or paywall (for example a pharmacopoeia subscription). Import it through a licensed feed if you have the rights |
| `region_group: cn` | `crawl4ai` (or `api`) | Firecrawl SaaS runs outside China; config validation rejects `cn + firecrawl` |
| `collector: api` | official API adapter | **Currently a stub**: returns `skipped`, never goes to the DLQ |
| `collector: crawl4ai` | Crawl4AI on Fargate | Needs `-c enable_fargate=true`, otherwise returns `skipped` |
| `collector: firecrawl`, `max_depth: 0` | Firecrawl `/v2/scrape` (synchronous) | Single-page sites, no webhook |
| `collector: firecrawl` | Firecrawl `/v2/crawl` + webhook | Default path |

Firecrawl request parameters (checked against docs.firecrawl.dev v2): `includePaths` / `excludePaths` (RE2 regexes on the URL path, no look-around), `maxDiscoveryDepth`, `limit`, `sitemap: include`, `webhook {url, metadata{site_id, run_id}, events[started, page, completed]}`, `scrapeOptions.formats = [markdown, changeTracking, json(schema, prompt)]`. The webhook signature is `X-Firecrawl-Signature: sha256=<HMAC-SHA256 of the raw body>`, verified with `hmac.compare_digest`.

## S3 layout

```
raw/{site_id}/{slug}.md                    collected page (webhook / Crawl4AI), history kept by S3 versioning
raw/{site_id}/{slug}.md.metadata.json
kb/{site_id}/{slug}/v0002.md               written by process, current version only; the Bedrock data source covers kb/ only
kb/{site_id}/{slug}/v0002.md.metadata.json
archive/{site_id}/{slug}/v0001/document.md  superseded or withdrawn versions (not in the knowledge base)
archive/{site_id}/{slug}/v0001/document.md.metadata.json
```

Sidecars use Bedrock's typed format (`{"metadataAttributes": {"k": {"value": {"type": "STRING", "stringValue": "..."}, "includeForEmbedding": false}}}`), at most 10 KB per file. Dates are stored as `NUMBER` (YYYYMMDD) so range filters work.

## Quick start

### 1. Local dry run (no AWS account needed)

Runs the whole flow with a fake collector and moto's in-memory AWS: round one creates v1 of every page, round two changes a page so it gets v2 and v1 becomes superseded, round three removes a site from the list and reconcile marks its documents withdrawn.

```bash
cd crawl2rag
uv venv -p 3.12 --seed .venv && source .venv/bin/activate   # or python3.12 -m venv .venv
pip install -e ".[dev,cdk]"
python scripts/dry_run.py                                    # config/sites.example.yaml by default
python scripts/dry_run.py examples/pharma/sites.yaml examples/pharma/metadata_schema.json
pytest -q
```

### 2. Deploy to AWS

Prerequisites: Node.js (for `npx aws-cdk`), AWS credentials, and a bootstrapped account and Region. The Lambda asset is bundled by cross-installing arm64 wheels with the local pip, so Docker is not needed. With Fargate enabled, the Crawl4AI image is built with the local Docker by default, or by CodeBuild with `-c collector_image=ecr` (see below), which needs no local Docker.

```bash
export CDK_DEFAULT_ACCOUNT=123456789012 CDK_DEFAULT_REGION=us-east-1
npx aws-cdk@2 bootstrap
npx aws-cdk@2 synth
npx aws-cdk@2 deploy \
  -c sites_config=examples/pharma/sites.yaml \
  -c metadata_schema=examples/pharma/metadata_schema.json \
  --parameters KnowledgeBaseId=NONE --parameters DataSourceId=NONE
```

After the deploy:

1. Store the Firecrawl secrets (the webhook secret is on the Advanced page of the Firecrawl console). Until you do, the webhook answers 503 to every request:
   ```bash
   aws secretsmanager put-secret-value --secret-id <FirecrawlSecretArn> \
     --secret-string '{"api_key":"fc-...","webhook_secret":"..."}'
   ```
2. Create the Bedrock managed knowledge base (type `MANAGED`, managed embeddings) and its S3 data source (managed connector, inclusion prefix `kb/`; sidecars sit next to their documents, so no metadataFilesPrefix): `python scripts/create_kb.py`. The script is idempotent and writes the stack outputs and the KB and data source IDs to the git-ignored `.env`. The PoC does not create the KB in CDK.
3. Deploy again with the KB and data source IDs: run `set -a; . ./.env; set +a`, then add `--parameters KnowledgeBaseId=$KB_ID --parameters DataSourceId=$DATA_SOURCE_ID`.
4. Subscribe to the SNS `TopicArn` (filter on the message attributes `status` / `priority` / `site_id`, for example only `superseded` for P0).
5. Trigger a run by hand instead of waiting for the schedule:
   ```bash
   aws lambda invoke --function-name <SchedulerFunctionName> \
     --payload '{"site_ids":["example-docs"],"force":true}' --cli-binary-format raw-in-base64-out out.json
   ```

Smoke test: `-c sites_config=examples/smoke/sites.yaml -c schedule_enabled=false` (2 public pages, max_depth 1, at most 5 pages per site, daily schedule off, trigger by hand).

### Crawl4AI collector (Fargate, image built by CodeBuild)

```bash
CTX="-c sites_config=examples/smoke/sites.yaml -c schedule_enabled=false \
     -c enable_fargate=true -c collector_image=ecr -c extract_model_id=us.amazon.nova-lite-v1:0"
npx aws-cdk@2 deploy Crawl2Rag $CTX --parameters KnowledgeBaseId=$KB_ID --parameters DataSourceId=$DATA_SOURCE_ID
python scripts/build_collector_image.py --sites examples/smoke/sites.yaml   # CodeBuild ARM small → ECR :latest
```

- With `collector_image=ecr` the stack adds a private ECR repository (scan on push, lifecycle keeps the last 3 images) and a CodeBuild project (ARM, smallest size, build logs kept for 1 week). The source zip is uploaded to `build/` in the bucket and expires after 1 day.
- The site list and the metadata schema are baked into the image: run the build script again after changing `sites_config`.
- Tasks run only when triggered (the submit Lambda calls `ecs:RunTask`); there is no long-running service. The VPC has public subnets only and no NAT.
- Measured on the smoke sites: a build takes about 3.4 minutes and costs about $0.014, the compressed image is about 1.1 GB; one task per site is billed about 70 seconds (2 vCPU / 4 GB), about $0.0015.

Optional CDK context: `schedule_enabled=false` (turns the daily schedule off), `enable_fargate=true` (Crawl4AI collector; creates a VPC with public subnets only and no NAT, or use `vpc_id=vpc-...`), `schedule_timezone` (default `Asia/Shanghai`, runs daily at 02:00).

### 3. Filter on metadata at retrieval time

```python
import boto3
rt = boto3.client("bedrock-agent-runtime")
rt.retrieve(
    knowledgeBaseId="ABCDEFGHIJ",
    retrievalQuery={"text": "What are the data integrity expectations for audit trails?"},
    # managed knowledge bases take managedSearchConfiguration (vectorSearchConfiguration is rejected)
    retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": 5, "filter": {"andAll": [
        {"equals": {"key": "status", "value": "current"}},
        {"greaterThanOrEquals": {"key": "publish_date", "value": 20230101}},
        {"in": {"key": "category", "value": ["regulation-guidance", "pharmacopoeia"]}},
    ]}}},
)
```

### 4. Search page on AWS Amplify (optional)

`web/search/` is a small search page for the knowledge base: a static page (`public/`) and a Node.js API (`server.mjs`) that calls Retrieve and reads the facet values (agency, category) from the `kb/` sidecars. Its Document lifecycle tab and version history read the `versions` and change log tables and the `archive/` prefix (see [Document lifecycle and versions](#document-lifecycle-and-versions)). It is hosted on AWS Amplify Gen 3 with the Node.js adapter (`/api/*` goes to the server, the rest is static) and is gated with IAM Identity Center sign-in. The browser never gets AWS credentials: the server runs with an IAM role that may only call Retrieve on this knowledge base, read `kb/` and `archive/`, and query the two tables (scan the `versions` table for the per-site counts).

Run it locally first (Node.js 22 or later, your AWS credentials; listens on 127.0.0.1:8765):

```bash
cd web/search && npm ci
printf 'KB_ID=%s\nKB_BUCKET=%s\nKB_REGION=%s\nVERSIONS_TABLE=%s\nCHANGES_TABLE=%s\nAWS_PROFILE=%s\n' \
  "$KB_ID" "$BUCKET_NAME" us-east-1 "$TABLE_NAME" "$CHANGES_TABLE_NAME" <profile> > .env.local
npm run dev
```

Deploy (a recent AWS CLI v2 with `aws amplifygen3`). Amplify Gen 3 has no typed integration for knowledge bases, so the app uses a `custom` integration, which needs the environments in `full` role-permissions mode. Create a least-privilege role per environment first, so the app never runs with the `PowerUserAccess` role that `create` makes:

```bash
cd web/search
APP=crawl2rag-search ACCOUNT_ID=123456789012 REGION=us-east-1
for ENV in preview production; do
  for f in trust-policy permissions-policy; do
    sed -e "s/__ACCOUNT_ID__/${ACCOUNT_ID}/g" -e "s/__REGION__/${REGION}/g" -e "s/__APP__/${APP}/g" \
        -e "s/__ENV__/${ENV}/g" -e "s/__KB_ID__/${KB_ID}/g" -e "s/__BUCKET__/${BUCKET_NAME}/g" \
        -e "s/__VERSIONS_TABLE__/${TABLE_NAME}/g" -e "s/__CHANGES_TABLE__/${CHANGES_TABLE_NAME}/g" iam/${f}.json > /tmp/${f}-${ENV}.json
  done
  aws iam create-role --role-name ${APP}-${ENV}-amplify --assume-role-policy-document file:///tmp/trust-policy-${ENV}.json
  aws iam put-role-policy --role-name ${APP}-${ENV}-amplify --policy-name ${APP} --policy-document file:///tmp/permissions-policy-${ENV}.json
done
aws amplifygen3 create --name ${APP} --role-permissions-mode full
for ENV in preview production; do
  aws amplifygen3 env edit --env ${ENV} --role-arn arn:aws:iam::${ACCOUNT_ID}:role/${APP}-${ENV}-amplify
done
aws amplifygen3 integration connect custom --name crawl2rag_kb --arn arn:aws:bedrock:${REGION}:${ACCOUNT_ID}:knowledge-base/${KB_ID} \
  --integ-env-var KB_ID=${KB_ID} --integ-env-var KB_BUCKET=${BUCKET_NAME} --integ-env-var KB_REGION=${REGION} \
  --integ-env-var VERSIONS_TABLE=${TABLE_NAME} --integ-env-var CHANGES_TABLE=${CHANGES_TABLE_NAME} -e preview -e production
```

`TABLE_NAME` and `CHANGES_TABLE_NAME` are in `.env` after `scripts/create_kb.py`. Without `VERSIONS_TABLE` and `CHANGES_TABLE` the page has no lifecycle tab. An app created before the lifecycle tab needs the two variables and the new policy statements: run the `sed` and `put-role-policy` lines above for each environment, then `aws amplifygen3 integ edit --name crawl2rag_kb --integ-env-var VERSIONS_TABLE=${TABLE_NAME} --integ-env-var CHANGES_TABLE=${CHANGES_TABLE_NAME}`, and deploy. The variables reach each environment with its next deployment.

Then gate the environments with IAM Identity Center and deploy:

```bash
aws amplifygen3 access-control edit --type team --instance-arn <identity-center-instance-arn> --group-id <group-id>
# per environment (preview, then production with -e production / --env production):
#   1. deploy a placeholder, 2. enable access control, 3. deploy web/search/
aws amplifygen3 access-control enable --env preview --scope all
aws amplifygen3 deploy                  # from web/search/; preview, prints the URL
```

- `access-control enable` fails with `ENABLE_FAILED` until the environment has a deployment. To keep the real page from ever being public, first deploy a one-file static placeholder to the environment: a folder with `public/index.html` and an `amplify.jsonc` of `{"name": "<app>", "deploy": {"install": "true", "build": "true", "output_directory": "public"}}`, deployed from that folder. Then enable access control and deploy `web/search/`. Production is served at `<app>.amplify.app`.
- `access-control edit --type team` looks up the Identity Center instance by itself; if it reports that none was found, pass `--instance-arn` and `--group-id`. Only members of that group can sign in. The group needs no permission sets.
- Once each environment uses its own role (`aws amplifygen3 env get -e <env>` shows `EnvironmentRoleArn`), the `PowerUserAccess` roles that `create` made are unused, and you can delete them.
- Turn on access logs with `aws amplifygen3 logs-config edit --access-log-cwl-sampling-rate 100 -e <env>`.

## Adding a site

1. Add an entry to the site list (for example `config/sites.yaml`):

   ```yaml
   - id: example-guidance          # lowercase letters, digits and -, unique
     name: Example Guidance
     url: https://example.com/guidance/
     category: regulation-guidance
     priority: P0                  # P0 | P1 | P2
     collector: firecrawl          # firecrawl | crawl4ai | api
     include_paths: ["guidance/.*"]
     exclude_paths: ["guidance/archive/.*"]
     max_depth: 2
     limit: 300
     schedule: weekly              # daily | weekly | monthly
     region_group: global          # global | cn
     access: public                # public | licensed
     static_metadata: {agency: Example Agency, region: US}
   ```
2. Validate it locally: `python -c "from crawl2rag.config import load_sites; load_sites('config/sites.yaml')"` (`cdk synth` validates first too, so a broken list is never deployed).
3. `npx aws-cdk@2 deploy -c sites_config=config/sites.yaml`. The site list is bundled into the Lambdas, so changing it needs a deploy.
4. After removing a site, run `python scripts/reconcile.py config/sites.yaml --apply` to mark its documents `withdrawn`.

Generate a site list from a spreadsheet: `python scripts/import_xlsx.py SITES.xlsx examples/pharma/import_rules.yaml -o config/sites.yaml` (the rules file defines the sheet, the column names and the lists of API, China and licensed sites).

Scheduling: the scheduler runs once a day; `weekly` / `monthly` sites are spread over the days of the week or month by a hash of the site id, so not every site is submitted on the same day. The schedule is stateless: a failed day waits for the next cycle (use `force` to catch up by hand).

## Metadata schema

`config/metadata_schema.example.json` is a JSON Schema; each property has two extension keys:

- `x-source`: `extract` (asked from the Firecrawl JSON extractor), `pipeline` (set by the pipeline: `source_url`, `crawl_date`, `content_hash`, `access` and so on), or `both` (`status`: the extracted value is a hint, for example a page that says draft guidance yields a `draft` version, and the pipeline decides the final value).
- `x-embed: true`: sets `includeForEmbedding`, so the value is added to the embedded text (good for title, agency, topics).

When several sources set the same attribute: LLM extraction < the site list's `static_metadata` < pipeline attributes. If the site list says `agency: FDA`, the sidecar says `FDA` however the extractor spells the agency, so agency filters do not miss documents. `static_metadata` cannot set pipeline attributes (`status`, `access`, `site_id` and so on); validation rejects such a site list. `process` skips pages whose text did not change, so after editing `static_metadata`, run `python scripts/apply_static_metadata.py SITES --apply` to update the existing documents, then `scripts/sync.py`.

JSON extraction costs extra Firecrawl credits per page; to turn it off, set `FIRECRAWL_EXTRACT` of the submit Lambda to `false`.

## Scripts

| Script | Purpose |
|---|---|
| `scripts/dry_run.py` | Local end-to-end demo (moto, no AWS) |
| `scripts/reconcile.py SITES [--apply\|--delete]` | Sites removed from the list (or made licensed) → their documents become withdrawn and move to archive/; `--delete` also deletes the archive/ copies. Reports only by default, exits 1 on drift |
| `scripts/evaluate.py eval/golden.example.json [--current-only] [--min-hit-rate 0.8]` | Golden-set evaluation, hit@k and MRR |
| `scripts/sync.py [--no-wait]` | Start an ingestion job now and wait for it; exits 1 if any document fails |
| `scripts/import_xlsx.py` | Generate a site list from a spreadsheet |
| `scripts/create_kb.py` | Idempotently create the managed knowledge base, its service role and the S3 data source; writes the IDs to `.env` |
| `scripts/kb_info.py` | Print the knowledge base ARN / ID, data source ID and Region (for AWS Quick); terminal output only |
| `scripts/apply_static_metadata.py SITES [--apply]` | Write the site list's `static_metadata` back to the current kb/ sidecars (documents whose text did not change are not processed again). Reports only by default, exits 1 on differences |
| `scripts/build_collector_image.py` | Build the Crawl4AI image in CodeBuild (arm64) and push it to ECR |
| `scripts/compare_collectors.py` | Compare Crawl4AI and Firecrawl output on the same pages |
| `scripts/backfill_lifecycle.py [--apply]` | Fill in times, reasons and change log items for versions written before the change log existed, from the S3 version history. Reports only by default, exits 1 if anything is missing; safe to run again |
| `scripts/draw_architecture.py [ICON_DIR]` | Regenerate the English and Chinese architecture diagrams (`docs/architecture.*`, `docs/architecture.zh-CN.*`, SVG + PNG) with the official AWS Architecture Icons; downloads the pinned icon release if no directory is given; the PNG needs Google Chrome |

Scripts read their settings from environment variables or the git-ignored `.env` (see `.env.example`).

Lambda dependencies: edit `requirements-lambda.in`, then regenerate the hash-pinned `requirements-lambda.txt` with the command at the top of that file.

## China Regions

- The China Regions (Beijing, Ningxia) **have no Amazon Bedrock, so no Bedrock Knowledge Bases**. The collection, S3 and versioning parts can be reused with the last step replaced by an Amazon OpenSearch Service vector index: add an indexer (chunking + embedding + writes to OpenSearch) and filter on `status` and other fields in OpenSearch. That indexer is not implemented yet (TODO).
- China sites use **Crawl4AI on Fargate** (`-c enable_fargate=true`) instead of Firecrawl SaaS, so no webhook is needed. Before deploying, check that the services used (for example EventBridge Scheduler and API Gateway HTTP APIs) are available in the target China Region.
- Licenses: **Crawl4AI** is Apache-2.0 with an attribution requirement: when you distribute or publicly use it, state prominently (in NOTICE, README or similar): "This product includes software developed by UncleCode (https://x.com/unclecode) as part of the Crawl4AI project (https://github.com/unclecode/crawl4ai)." This repository includes the statement in NOTICE and in the command-line output of the Crawl4AI task. **Self-hosted Firecrawl** is AGPL-3.0: if you modify it and offer it over a network, the AGPL requires you to publish your modified source; check your compliance requirements first. crawl2rag only calls Firecrawl over HTTP (`FIRECRAWL_API_URL` can point to a self-hosted instance).

## When to add Step Functions (optional, not included)

SQS + Lambda + webhook is enough for the default stack. Add Step Functions when you need:

- **Human review**: new versions enter as `draft` and wait for a reviewer's approval (`waitForTaskToken`) before they become `current` and trigger ingestion. Useful when regulatory content must be reviewed before publication.
- **Very large backfills**: Distributed Map runs thousands of URLs or sites in parallel (for example the first import, or a full rebuild after changing the embedding model) with controlled concurrency and failure tolerance.
- **Audit visibility**: when you need every step of every run, with inputs, outputs and failure points, visible in the console and kept as long-term execution history.

## Security

- **Turn on GuardDuty Malware Protection for S3** (not in the CDK stack): scan the bucket (at least the `raw/` prefix), so crawled PDFs and attachments are scanned before they reach the knowledge base; the bucket policy can deny reads of infected objects based on the scan result tag (`GuardDutyMalwareScanStatus`).
- The webhook is an API Gateway HTTP API route (`POST /firecrawl`, throttled, with access logs) rather than a public Lambda Function URL: the Lambda permission is granted to this API only, not to `Principal: *`, which some organizations remove automatically.
- The webhook refuses every request while the secret is unset, still the deploy-time placeholder `REPLACE_ME`, or shorter than 16 characters (503 and an error log), so nobody can sign with the public placeholder between the deploy and the moment you store the real secret. After that, every request must carry a valid HMAC signature, then its `site_id` must be in the site list and the page URL on that site's domain, before anything is written to S3. Signature failures are logged with the source IP and request ID.
- Two checks guard writing and publishing: sites with `access: licensed` are refused on every write path (webhook, single-page scrape, Crawl4AI CLI), and `process` publishes only `raw/` objects of public sites in the site list.
- `static_metadata` cannot set pipeline attributes (`status`, `access`, `site_id` and so on): validation rejects it, and `apply_static_metadata.py` skips those keys too.
- The change log is append-only for the pipeline: `process` may only `PutItem` on it, each item with a condition that it does not exist yet, so a version's history cannot be rewritten through the Lambda.
- Secrets live only in Secrets Manager (Firecrawl key, webhook secret) or the ignored `.env`; they never appear in code or logs.
- Lambda dependencies are pinned with versions and hashes in `requirements-lambda.txt` (generated from `requirements-lambda.in`), so pip installs in hash-checking mode and accepts no other artifact, from any index.
- Knowledge base service role: every run of `create_kb.py` rewrites the trust policy (Bedrock knowledge bases of this account only) and the permission policy (`ListBucket` limited to the `kb/` prefix, `GetObject` on `kb/*` only).
- Bucket: versioning, Block Public Access, TLS enforced, SSE-S3; noncurrent versions under `raw/` expire after 365 days. DynamoDB has PITR.
- Only public content is collected; sites with `access: licensed` are never crawled. Firecrawl honors robots.txt; Crawl4AI tasks enable `check_robots_txt` and rate limiting.

### Known trade-offs

These points come from an AWS Security Agent scan; they are deliberate PoC trade-offs, so review them before production use:

- **One webhook secret for all sites**: Firecrawl has one webhook signing secret per team, so it cannot be split per site. Whoever holds it can write or withdraw pages for any listed site (a validly signed `removed` event is the normal path for a page that disappeared). Rotate it in the Firecrawl console and in Secrets Manager; the Lambdas pick it up within 5 minutes.
- **Site scope is checked by host name**: `same_site` accepts the site's host and its subdomains, regardless of path. Do not list a public site on the same host as a `licensed` one.
- **Crawl4AI tasks run in public subnets**: to avoid NAT cost, the default VPC has public subnets only and tasks get a public IP; the security group allows egress only, no inbound rules. For production, use `-c vpc_id=...` with private subnets behind a NAT.
- **Log retention**: Lambda, container and API access logs are kept 30 days and deleted with the stack. The bucket has no S3 server access logs and no CloudTrail data events (they cost extra); turn them on at the account level if you need object-level audit.
- **Admin scripts run with the operator's credentials**: `reconcile.py --delete` and `apply_static_metadata.py --apply` rewrite or delete live documents. CloudTrail records management calls; S3 object writes are recorded only with data events. For production, give these scripts a dedicated role.

## Limitations and TODO

- `collector: api` is a stub (the entry points of the official APIs are listed in `src/crawl2rag/collectors/api.py`).
- Firecrawl signatures carry no timestamp, so replay is possible in theory; writes are idempotent (deterministic keys + content hash), so a replay creates no new version. For a stricter check, record `webhookId` and reject duplicates.
- The China-Region OpenSearch indexer is not implemented.
- The same content at two URLs is deduplicated only when identical (hash), not when near-identical.

## Crawl4AI collector settings and comparison

Crawl4AI page handling is tuned per site (Firecrawl ignores these settings):

```yaml
    crawl4ai:
      wait_for: "css:article.page h1"   # pages rendered by JavaScript: wait for the content
      target_elements: ["article.page"] # only these elements become Markdown; links on the whole page are still followed
      excluded_selector: "aside, form"
      markdown: raw                     # fit (pruned, default) or raw
```

Optional LLM metadata extraction (`crawl2rag.extract`, Bedrock Converse with the same metadata schema): `--extract-model us.amazon.nova-lite-v1:0` locally, `-c extract_model_id=...` on Fargate. The comparison with Firecrawl is in [docs/collector-comparison.md](docs/collector-comparison.md); `scripts/compare_collectors.py` reproduces it.

## Connecting AWS Quick

See [docs/quick-integration.md](docs/quick-integration.md). `python scripts/kb_info.py` prints the knowledge base ARN.

## Acknowledgements

Sources and licenses of reused code are listed in [NOTICE](NOTICE): aws-samples/sample-crawl4ai-bedrock-knowledge-base (MIT-0) and luminati-io/bedrock-web-kb-brightdata (MIT-0).
