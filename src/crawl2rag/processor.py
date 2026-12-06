"""Turn one raw page into a versioned knowledge-base document.

Steps for raw/{doc_key}.md:
  1. hash the Markdown, read the raw sidecar
  2. skip exact duplicates of another live document (port of the batch dedup in
     bedrock-web-kb-brightdata s3_loader.put_documents, MIT-0, made per-document with
     a DynamoDB hash index)
  3. plan the version transition (versioning.plan_transition)
  4. write kb/{doc_key}/vNNNN.md + sidecar, move the old version to archive/
  5. commit to DynamoDB last (the commit point; a retry redoes 4 idempotently)
  6. publish status changes to SNS and nudge the debounced ingest queue
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import ClientError

from crawl2rag import layout, sidecar
from crawl2rag.hashing import content_hash
from crawl2rag.versioning import Action, Plan, Status, VersionRecord, VersionStore, plan_transition

logger = logging.getLogger(__name__)

# Raw-only bookkeeping that is not useful as a KB filter.
_RAW_ONLY = {"change_status", "job_id"}


@dataclass
class Outcome:
    doc_key: str
    action: str
    reason: str
    version: int | None = None
    status: str | None = None


@dataclass
class Sinks:
    sns: Any = None
    topic_arn: str | None = None
    sqs: Any = None
    ingest_queue_url: str | None = None


def _get_json(s3: Any, bucket: str, key: str) -> dict[str, Any] | None:
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise


def _patch_status(doc: dict[str, Any], status: Status, superseded_by: int | None) -> None:
    attrs = doc.setdefault("metadataAttributes", {})
    attrs["status"] = {"value": {"type": "STRING", "stringValue": str(status)}, "includeForEmbedding": False}
    if superseded_by is not None:
        attrs["superseded_by"] = {"value": {"type": "NUMBER", "numberValue": superseded_by},
                                  "includeForEmbedding": False}


def archive_version(s3: Any, bucket: str, key: str, version: int, status: Status,
                    superseded_by: int | None = None) -> str:
    """Move one version from kb/ to archive/, updating its sidecar status. Idempotent.

    Copy first, delete last: a retry after a crash finds the archive copy and only
    finishes the delete. Deleting from kb/ is what removes the chunks on the next sync.
    """
    src, dst = layout.kb_key(key, version), layout.archive_key(key, version)
    doc = _get_json(s3, bucket, layout.sidecar_key(src)) or _get_json(s3, bucket, layout.sidecar_key(dst))
    if doc is None:
        logger.warning("no sidecar for %s v%s in kb/ or archive/", key, version)
        return dst
    try:
        s3.copy_object(Bucket=bucket, Key=dst, CopySource={"Bucket": bucket, "Key": src},
                       ContentType="text/markdown; charset=utf-8", MetadataDirective="REPLACE")
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("NoSuchKey", "404"):
            raise
        logger.info("%s already moved", src)
    _patch_status(doc, status, superseded_by)
    s3.put_object(Bucket=bucket, Key=layout.sidecar_key(dst), Body=sidecar.dumps(doc).encode("utf-8"),
                  ContentType="application/json")
    s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": src}, {"Key": layout.sidecar_key(src)}]})
    return dst


def _notify(sinks: Sinks, record: VersionRecord, previous: str | None, attrs: dict[str, Any]) -> None:
    if sinks.sns and sinks.topic_arn:
        message = {
            "doc_key": record.doc_key,
            "version": record.version,
            "status": str(record.status),
            "previous_status": previous,
            "source_url": record.source_url,
            "title": attrs.get("title"),
            "site_id": attrs.get("site_id"),
        }
        attributes = {"status": str(record.status), "site_id": attrs.get("site_id"), "priority": attrs.get("priority")}
        sinks.sns.publish(
            TopicArn=sinks.topic_arn,
            Subject=f"crawl2rag: {record.doc_key} -> {record.status}"[:100],
            Message=json.dumps(message, ensure_ascii=False),
            # Subscribers can filter on these, for example only P0 or only withdrawn.
            MessageAttributes={k: {"DataType": "String", "StringValue": str(v)} for k, v in attributes.items() if v},
        )


def _nudge_ingest(sinks: Sinks, reason: str) -> None:
    if sinks.sqs and sinks.ingest_queue_url:
        sinks.sqs.send_message(QueueUrl=sinks.ingest_queue_url, MessageBody=json.dumps({"reason": reason}))


def process_raw(
    s3: Any, bucket: str, raw_md_key: str, store: VersionStore, schema: dict[str, Any], sinks: Sinks | None = None
) -> Outcome:
    sinks = sinks or Sinks()
    key = layout.doc_key_from_raw(raw_md_key)
    markdown = s3.get_object(Bucket=bucket, Key=raw_md_key)["Body"].read().decode("utf-8")
    raw_meta = _get_json(s3, bucket, layout.sidecar_key(raw_md_key)) or {}
    attrs = sidecar.read_sidecar(raw_meta)
    change_status = attrs.get("change_status")
    new_hash = content_hash(markdown)

    if change_status != "removed":
        duplicate_of = store.live_duplicate(new_hash, key)
        if duplicate_of:
            return Outcome(key, "skip", f"exact duplicate of {duplicate_of}")

    latest = store.latest(key)
    # The lifecycle status is decided here, not by the LLM extractor: an overview page
    # that lists draft guidances is not itself a draft. The extracted label is kept
    # as the `doc_status` attribute for filtering.
    plan = plan_transition(latest, new_hash, change_status)
    if plan.action is Action.SKIP:
        return Outcome(key, "skip", plan.reason)
    if plan.action is Action.WITHDRAW:
        return _withdraw(s3, bucket, key, latest, plan, store, sinks, attrs)

    new = VersionRecord(
        doc_key=key,
        version=plan.new_version,
        content_hash=new_hash,
        status=plan.new_status,
        source_url=attrs.get("source_url", ""),
        crawl_date=int(attrs.get("crawl_date") or 0),
        kb_key=layout.kb_key(key, plan.new_version),
        supersedes=latest.version if plan.retire else None,
        title=attrs.get("title") or None,
        collector=attrs.get("collector") or None,
    )
    kb_attrs = {k: v for k, v in attrs.items() if k not in _RAW_ONLY}
    kb_attrs.update(
        {
            "status": str(new.status),
            "content_hash": new_hash[:16],
            "kb_version": new.version,
            "doc_key": key,
        }
    )
    s3.put_object(
        Bucket=bucket,
        Key=layout.sidecar_key(new.kb_key),
        Body=sidecar.dumps(sidecar.build_sidecar(kb_attrs, schema)).encode("utf-8"),
        ContentType="application/json",
    )
    s3.put_object(Bucket=bucket, Key=new.kb_key, Body=markdown.encode("utf-8"), ContentType="text/markdown; charset=utf-8")
    for version, status in plan.retire:
        archive_version(s3, bucket, key, version, status, new.version)

    store.commit(plan, new, key, _detail(new, attrs))

    _notify(sinks, new, str(latest.status) if latest else None, attrs)
    for version, status in plan.retire:
        _notify(sinks, VersionRecord(**{**latest.__dict__, "status": status, "superseded_by": new.version}),
                str(latest.status), attrs)
    _nudge_ingest(sinks, key)
    return Outcome(key, "create", plan.reason, new.version, str(new.status))


def _detail(record: VersionRecord, attrs: dict[str, Any]) -> dict[str, Any]:
    """What the change log shows about the document besides its versions."""
    return {"title": attrs.get("title") or record.title, "source_url": record.source_url or attrs.get("source_url"),
            "collector": attrs.get("collector") or record.collector}


def _withdraw(
    s3: Any, bucket: str, key: str, latest: VersionRecord, plan: Plan, store: VersionStore, sinks: Sinks,
    attrs: dict[str, Any],
) -> Outcome:
    archive_version(s3, bucket, key, latest.version, Status.WITHDRAWN)
    store.commit(plan, None, key, _detail(latest, attrs))
    _notify(sinks, VersionRecord(**{**latest.__dict__, "status": Status.WITHDRAWN}), str(latest.status), attrs)
    _nudge_ingest(sinks, key)
    return Outcome(key, "withdraw", plan.reason, latest.version, str(Status.WITHDRAWN))


def withdraw_doc(s3: Any, bucket: str, record: VersionRecord, store: VersionStore, sinks: Sinks | None = None,
                 reason: str = "reconcile") -> Outcome:
    """Withdraw a live version without a new crawl (used by reconcile)."""
    plan = Plan(Action.WITHDRAW, reason, retire=[(record.version, Status.WITHDRAWN)])
    return _withdraw(s3, bucket, record.doc_key, record, plan, store, sinks or Sinks(), {"site_id": record.doc_key.split("/")[0]})
