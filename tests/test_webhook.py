import base64
import hashlib
import hmac
import json

from crawl2rag import layout
from crawl2rag.collectors.firecrawl import verify_signature
from crawl2rag.handlers.webhook import handle
from crawl2rag.storage import RawWriter
from tests.conftest import BUCKET

SECRET = "test-webhook-secret"


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def page_event(site_id="example-docs", url="https://example.com/docs/a", success=True):
    return {
        "success": success, "type": "crawl.page", "id": "job-1", "webhookId": "w-1",
        "data": [{"markdown": "# A\n\nbody", "metadata": {"url": url, "sourceURL": url, "title": "A", "statusCode": 200},
                  "changeTracking": {"changeStatus": "new"}, "json": {"title": "Doc A", "publish_date": "2025-03-01"}}],
        "metadata": {"site_id": site_id, "run_id": "r1"},
    }


def lambda_event(body: bytes, signature: str | None, b64: bool = False):
    headers = {"content-type": "application/json"}
    if signature:
        headers["X-Firecrawl-Signature"] = signature
    return {"requestContext": {"http": {"method": "POST"}}, "headers": headers,
            "body": base64.b64encode(body).decode() if b64 else body.decode(), "isBase64Encoded": b64}


def test_verify_signature():
    body = b'{"a":1}'
    assert verify_signature(SECRET, body, sign(body))
    assert verify_signature(SECRET, body, sign(body).upper().replace("SHA256=", "sha256="))
    assert not verify_signature(SECRET, body + b" ", sign(body))  # body changed
    assert not verify_signature(SECRET, body, sign(body, "other-secret"))
    assert not verify_signature(SECRET, body, None)
    assert not verify_signature(SECRET, body, "sha1=" + sign(body).split("=", 1)[1])
    assert not verify_signature(SECRET, body, "garbage")
    assert not verify_signature("", body, sign(body, ""))  # unset secret never passes


def test_rejects_bad_signature(aws, schema, sites):
    body = json.dumps(page_event()).encode()
    writer = RawWriter(aws["s3"], BUCKET, schema)
    assert handle(lambda_event(body, None), SECRET, sites, writer)["statusCode"] == 401
    assert handle(lambda_event(body, sign(b"other")), SECRET, sites, writer)["statusCode"] == 401
    assert aws["s3"].list_objects_v2(Bucket=BUCKET).get("KeyCount") == 0


def test_writes_page_and_sidecar(aws, schema, sites):
    body = json.dumps(page_event()).encode()
    resp = handle(lambda_event(body, sign(body), b64=True), SECRET, sites, RawWriter(aws["s3"], BUCKET, schema))
    assert resp["statusCode"] == 200
    key = layout.raw_key("example-docs", "https://example.com/docs/a")
    assert aws["s3"].get_object(Bucket=BUCKET, Key=key)["Body"].read().startswith(b"# A")
    meta = json.loads(aws["s3"].get_object(Bucket=BUCKET, Key=key + ".metadata.json")["Body"].read())
    attrs = meta["metadataAttributes"]
    assert attrs["title"]["value"]["stringValue"] == "Doc A"
    assert attrs["publish_date"]["value"] == {"type": "NUMBER", "numberValue": 20250301}
    assert attrs["change_status"]["value"]["stringValue"] == "new"


def test_ignores_unknown_site_and_out_of_scope(aws, schema, sites):
    writer = RawWriter(aws["s3"], BUCKET, schema)
    for event in (page_event(site_id="nope"), page_event(url="https://attacker.example.net/x")):
        body = json.dumps(event).encode()
        assert handle(lambda_event(body, sign(body)), SECRET, sites, writer)["statusCode"] == 200
    assert aws["s3"].list_objects_v2(Bucket=BUCKET).get("KeyCount") == 0


def test_failed_page_and_completed_are_acknowledged(aws, schema, sites):
    writer = RawWriter(aws["s3"], BUCKET, schema)
    for event in (page_event(success=False), {"success": True, "type": "crawl.completed", "id": "job-1",
                                               "data": [], "metadata": {"site_id": "example-docs"}}):
        body = json.dumps(event).encode()
        assert handle(lambda_event(body, sign(body)), SECRET, sites, writer)["statusCode"] == 200
    assert aws["s3"].list_objects_v2(Bucket=BUCKET).get("KeyCount") == 0


def test_placeholder_or_short_secret_never_authenticates():
    body = b'{"a":1}'
    for secret in ("REPLACE_ME", "short-secret", "abc" + " " * 13, " REPLACE_ME\n" + " " * 8):
        assert not verify_signature(secret, body, sign(body, secret))
        assert not verify_signature(secret, body, sign(body, secret.strip()))
    assert verify_signature(SECRET + "\n", body, sign(body))  # trailing newline from a paste is ignored


def test_non_ascii_signature_header_is_rejected_not_crashing():
    assert not verify_signature(SECRET, b"{}", "sha256=\u00e9\u00e9")


def test_webhook_fails_closed_on_placeholder_secret(aws, schema, sites):
    body = json.dumps(page_event()).encode()
    writer = RawWriter(aws["s3"], BUCKET, schema)
    resp = handle(lambda_event(body, sign(body, "REPLACE_ME")), "REPLACE_ME", sites, writer)
    assert resp["statusCode"] == 503
    assert "Contents" not in aws["s3"].list_objects_v2(Bucket=BUCKET, Prefix=layout.RAW_PREFIX)
