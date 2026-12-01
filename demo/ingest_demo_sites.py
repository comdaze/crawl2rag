#!/usr/bin/env python3
"""Redeploy the stack with demo/sites.yaml, crawl the new demo sites once, wait for ingestion.
    nohup demo/.venv/bin/python demo/ingest_demo_sites.py > /dev/null 2>&1 < /dev/null &
Runs detached; progress goes to demo/.cache/ingest/driver.log and the result to summary.txt in
the same folder. Stops at the first failed step. Needs AWS_PROFILE (default "global") with
rights to deploy the Crawl2Rag stack, and the repo's .env from scripts/create_kb.py.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "demo" / ".cache" / "ingest"
STACK = "Crawl2Rag"
CDK_CLI = "aws-cdk@2.1149.0"  # pinned CLI version, the one this script was run with
NEW_SITES = ["fda-data-integrity-guidance", "fda-cgmp-qa", "ema-gmp-gdp-qa", "mhra-gmp-gdp", "who-gmp-qa"]
CONTEXT = ["-c", "sites_config=demo/sites.yaml", "-c", "schedule_enabled=false"]
WAIT_MINUTES = 60


def log(msg: str) -> None:
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    with open(OUT / "driver.log", "a") as f:
        f.write(line + "\n")


def run(name: str, cmd: list[str], env: dict) -> None:
    log(f"{name}: start")
    with open(OUT / f"{name}.txt", "w") as f:
        rc = subprocess.run(cmd, cwd=ROOT, env=env, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
    log(f"{name}: exit {rc}")
    if rc:
        log(f"STOP: {name} failed, see {name}.txt")
        sys.exit(rc)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k, v)
    os.environ.setdefault("AWS_PROFILE", "global")
    session = boto3.Session(region_name=os.environ["AWS_DEFAULT_REGION"])
    account = session.client("sts").get_caller_identity()["Account"]
    # No index override: requirements-lambda.txt is hash-pinned, and PIP_INDEX_URL from the
    # caller's environment (if any) is inherited as is.
    env = dict(os.environ, CDK_DEFAULT_ACCOUNT=account, CDK_DEFAULT_REGION=session.region_name,
               PATH=f"{ROOT / '.venv' / 'bin'}:{os.environ['PATH']}")
    params = ["--parameters", f"KnowledgeBaseId={os.environ['KB_ID']}",
              "--parameters", f"DataSourceId={os.environ['DATA_SOURCE_ID']}"]
    log(f"account {account}, region {session.region_name}, stack {STACK}")
    run("cdk-diff", ["npx", "--yes", CDK_CLI, "diff", STACK, *CONTEXT, *params], env)
    run("cdk-deploy", ["npx", "--yes", CDK_CLI, "deploy", STACK, *CONTEXT, *params, "--require-approval", "never"], env)

    t0 = datetime.now(timezone.utc)
    lam = session.client("lambda")
    resp = lam.invoke(FunctionName=os.environ["SCHEDULER_FUNCTION"],
                      Payload=json.dumps({"site_ids": NEW_SITES, "force": True}).encode())
    log(f"scheduler invoked: {resp['Payload'].read().decode()[:500]}")

    cf = session.client("cloudformation")
    res = cf.describe_stack_resources(StackName=STACK)["StackResources"]
    queues = {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in res if r["ResourceType"] == "AWS::SQS::Queue"}
    log_groups = [r["PhysicalResourceId"] for r in res if r["ResourceType"] == "AWS::Logs::LogGroup"]
    sqs, s3, agent = session.client("sqs"), session.client("s3"), session.client("bedrock-agent")

    def depth(prefix: str) -> int:
        url = next(v for k, v in queues.items() if k.startswith(prefix))
        a = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages",
                                                                   "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
        return int(a["ApproximateNumberOfMessages"]) + int(a["ApproximateNumberOfMessagesNotVisible"])

    def kb_docs() -> list[str]:
        keys = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=os.environ["BUCKET_NAME"], Prefix="kb/"):
            keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".md")]
        return sorted(keys)

    def jobs() -> list[dict]:
        out = agent.list_ingestion_jobs(knowledgeBaseId=os.environ["KB_ID"], dataSourceId=os.environ["DATA_SOURCE_ID"],
                                        sortBy={"attribute": "STARTED_AT", "order": "DESCENDING"}, maxResults=10)
        return [j for j in out["ingestionJobSummaries"] if j["startedAt"] >= t0]

    prev, stable = None, 0
    deadline = time.time() + WAIT_MINUTES * 60
    while time.time() < deadline:
        time.sleep(60)
        docs, js = kb_docs(), jobs()
        site_q, ingest_q = depth("SiteQueue"), depth("IngestQueue")
        running = [j for j in js if j["status"] in ("STARTING", "IN_PROGRESS")]
        stable = stable + 1 if docs == prev else 0
        prev = docs
        log(f"kb docs {len(docs)}, site queue {site_q}, ingest queue {ingest_q}, "
            f"jobs since start {[(j['status']) for j in js]}")
        if js and not running and site_q == 0 and ingest_q == 0 and stable >= 2:
            break
    else:
        log("STOP: timed out waiting for ingestion")

    errors = []
    logs = session.client("logs")
    for group in log_groups:
        try:
            ev = logs.filter_log_events(logGroupName=group, startTime=int(t0.timestamp() * 1000),
                                        filterPattern="?ERROR ?Traceback ?WARNING", limit=20)["events"]
            errors += [f"{group.split('/')[-1]}: {e['message'].strip()[:300]}" for e in ev]
        except Exception as e:  # noqa: BLE001
            errors.append(f"{group}: could not read logs ({type(e).__name__})")
    summary = {
        "started": t0.isoformat(), "finished": datetime.now(timezone.utc).isoformat(),
        "kb_documents": kb_docs(),
        "ingestion_jobs": [{"status": j["status"], "started": j["startedAt"].isoformat(),
                            "statistics": j.get("statistics")} for j in jobs()],
        "site_dlq": depth("SiteDLQ"), "process_dlq": depth("ProcessDLQ"), "ingest_dlq": depth("IngestDLQ"),
        "log_warnings_and_errors": errors,
    }
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    log("done, see summary.json")


if __name__ == "__main__":
    main()
