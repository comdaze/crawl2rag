import json

import boto3
import pytest
from moto import mock_aws

from crawl2rag.collectors.base import Collector, SubmitResult
from crawl2rag.handlers import runtime, scheduler, submit
from tests.conftest import REGION, ROOT


@pytest.fixture(autouse=True)
def _config_env(monkeypatch):
    monkeypatch.setenv("SITES_CONFIG", str(ROOT / "config/sites.example.yaml"))
    monkeypatch.setenv("METADATA_SCHEMA", str(ROOT / "config/metadata_schema.example.json"))
    runtime.client.cache_clear()


def test_scheduler_queues_one_message_per_due_site(monkeypatch):
    with mock_aws():
        sqs = boto3.client("sqs", region_name=REGION)
        url = sqs.create_queue(QueueName="sites")["QueueUrl"]
        monkeypatch.setenv("SITE_QUEUE_URL", url)
        out = scheduler.handler({"force": True, "date": "2026-01-05"}, None)
        assert sorted(out["queued"]) == ["example-api", "example-cn", "example-docs", "example-news"]
        bodies = [json.loads(m["Body"]) for m in sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10)["Messages"]]
        assert {b["site_id"] for b in bodies} == set(out["queued"])


class Flaky(Collector):
    name = "flaky"

    def submit(self, site, run):
        if site.id == "example-news":
            raise RuntimeError("HTTP 429")
        return SubmitResult("submitted", job_id="j")


def test_submit_reports_partial_batch_failures():
    records = [{"messageId": f"m{i}", "body": json.dumps({"site_id": sid, "run_id": "r"})}
               for i, sid in enumerate(["example-docs", "example-news", "unknown-site", "example-paywalled"])]
    out = submit.handler({"Records": records}, None, collector_factory=lambda kind: Flaky())
    # Only the failing site is retried; unknown and licensed sites are dropped, not retried.
    assert out == {"batchItemFailures": [{"itemIdentifier": "m1"}]}


def test_secret_cache_expires(monkeypatch):
    calls = []

    class FakeSM:
        def get_secret_value(self, SecretId):
            calls.append(SecretId)
            return {"SecretString": json.dumps({"api_key": f"k{len(calls)}", "webhook_secret": "w"})}

    monkeypatch.setenv("FIRECRAWL_SECRET_ARN", "secret-id")
    monkeypatch.setattr(runtime, "client", lambda service: FakeSM())
    runtime._secret_cache.update(value=None, expires=0.0)
    clock = [1000.0]
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    assert runtime.firecrawl_secret()["api_key"] == "k1"
    assert runtime.firecrawl_secret()["api_key"] == "k1"  # cached
    clock[0] += runtime._SECRET_TTL_SECONDS + 1
    assert runtime.firecrawl_secret()["api_key"] == "k2"  # refreshed after the TTL


def test_process_skips_raw_objects_of_unknown_sites(monkeypatch, _config_env):
    from crawl2rag.handlers import process
    monkeypatch.setenv("TABLE_NAME", "t")
    called = []
    monkeypatch.setattr(process, "process_raw", lambda *a, **k: called.append(a))
    monkeypatch.setattr(runtime, "client", lambda service: None)
    monkeypatch.setattr(runtime, "table", lambda name: None)
    event = {"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": key}}}
                         for key in ("raw/not-in-list/a.md", "raw/example-paywalled/a.md")]}
    out = process.handler(event, None)
    assert called == []
    assert [o["action"] for o in out["outcomes"]] == ["skip", "skip"]
