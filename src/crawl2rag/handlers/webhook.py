"""Lambda Function URL receiving Firecrawl webhooks.

Verifies X-Firecrawl-Signature over the raw body before parsing anything, checks the
site id against the site list, then writes each page to raw/ in S3. Returns fast:
heavy work happens in `process`, triggered by the S3 event.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

from crawl2rag.collectors.firecrawl import SIGNATURE_HEADER, parse_webhook, verify_signature, webhook_secret_usable
from crawl2rag.handlers import runtime
from crawl2rag.storage import RawWriter

logger = logging.getLogger(__name__)

_MAX_BODY = 6 * 1024 * 1024  # Lambda request payload limit


def _response(status: int, body: str = "") -> dict[str, Any]:
    return {"statusCode": status, "headers": {"Content-Type": "text/plain"}, "body": body}


def raw_body(event: dict[str, Any]) -> bytes:
    body = event.get("body") or ""
    return base64.b64decode(body) if event.get("isBase64Encoded") else body.encode("utf-8")


def handle(event: dict[str, Any], secret: str, sites, writer: RawWriter | None) -> dict[str, Any]:
    if (event.get("requestContext", {}).get("http", {}).get("method") or "POST").upper() != "POST":
        return _response(405)
    ctx = event.get("requestContext", {})
    caller = {"source_ip": ctx.get("http", {}).get("sourceIp"), "request_id": ctx.get("requestId")}
    if not webhook_secret_usable(secret):
        # Fail closed: the stack seeds the secret with a placeholder that anyone could sign with.
        logger.error("rejected webhook: webhook_secret is unset or the placeholder; set it in Secrets Manager %s", caller)
        return _response(503, "webhook secret not configured")
    body = raw_body(event)
    if len(body) > _MAX_BODY:
        return _response(413)
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if not verify_signature(secret, body, headers.get(SIGNATURE_HEADER)):
        logger.warning("rejected webhook: bad or missing signature %s", caller)
        return _response(401, "invalid signature")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return _response(400, "invalid json")
    hook = parse_webhook(payload)
    site = sites.get(str(hook.metadata.get("site_id", "")))
    if site is None:
        logger.warning("webhook for unknown site %r (job %s)", hook.metadata.get("site_id"), hook.job_id)
        return _response(200, "ignored")  # 2xx so Firecrawl does not retry forever

    if hook.type == "crawl.page" and not hook.success:
        logger.warning("page failed in job %s (%s): %s", hook.job_id, site.id, hook.error)
    elif hook.type == "crawl.page":
        written = [k for k in (writer.write(site, p, "firecrawl", hook.job_id) for p in hook.pages) if k]
        logger.info("job %s (%s): wrote %d of %d page(s)", hook.job_id, site.id, len(written), len(hook.pages))
    else:
        # crawl.completed is always success=true; failed pages arrive as crawl.page events.
        logger.info("job %s (%s): %s", hook.job_id, site.id, hook.type)
    return _response(200, "ok")


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    writer = RawWriter(runtime.client("s3"), runtime.env("BUCKET_NAME"), runtime.metadata_schema())
    return handle(event, runtime.firecrawl_secret().get("webhook_secret", ""), runtime.sites(), writer)
