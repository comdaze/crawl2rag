"""Document versions: pure transition rules plus a DynamoDB store.

Table: partition key doc_key (S), sort key version (N).
GSI `by_hash`: partition key content_hash (S), used for exact-duplicate suppression.

Status lifecycle
  draft | current   a live version (draft when the page says it is a draft)
  superseded        replaced by a newer version of the same doc_key
  withdrawn         the page was removed, or its site left the site list
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

from boto3.dynamodb.conditions import Key

from crawl2rag import layout


class Status(StrEnum):
    DRAFT = "draft"
    CURRENT = "current"
    WITHDRAWN = "withdrawn"
    SUPERSEDED = "superseded"


LIVE = {Status.DRAFT, Status.CURRENT}

# Table definition for tests and the local dry run (the CDK stack mirrors it).
TABLE_DEFINITION = {
    "KeySchema": [{"AttributeName": "doc_key", "KeyType": "HASH"}, {"AttributeName": "version", "KeyType": "RANGE"}],
    "AttributeDefinitions": [
        {"AttributeName": "doc_key", "AttributeType": "S"},
        {"AttributeName": "version", "AttributeType": "N"},
        {"AttributeName": "content_hash", "AttributeType": "S"},
    ],
    "GlobalSecondaryIndexes": [
        {
            "IndexName": "by_hash",
            "KeySchema": [{"AttributeName": "content_hash", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "ALL"},
        }
    ],
    "BillingMode": "PAY_PER_REQUEST",
}


@dataclass
class VersionRecord:
    doc_key: str
    version: int
    content_hash: str
    status: Status
    source_url: str
    crawl_date: int
    kb_key: str = ""
    supersedes: int | None = None
    superseded_by: int | None = None
    archived_key: str | None = None  # set when the version moves out of kb/

    def to_item(self) -> dict[str, Any]:
        item = {k: v for k, v in asdict(self).items() if v is not None}
        item["status"] = str(self.status)
        return item

    @classmethod
    def from_item(cls, item: dict[str, Any]) -> VersionRecord:
        def opt_int(name: str) -> int | None:
            return int(item[name]) if item.get(name) is not None else None

        return cls(
            doc_key=item["doc_key"],
            version=int(item["version"]),
            content_hash=item["content_hash"],
            status=Status(item["status"]),
            source_url=item["source_url"],
            crawl_date=int(item["crawl_date"]),
            kb_key=item.get("kb_key", ""),
            supersedes=opt_int("supersedes"),
            superseded_by=opt_int("superseded_by"),
            archived_key=item.get("archived_key"),
        )


class Action(StrEnum):
    SKIP = "skip"
    CREATE = "create"
    WITHDRAW = "withdraw"


@dataclass
class Plan:
    action: Action
    reason: str
    new_version: int | None = None
    new_status: Status | None = None
    retire: list[tuple[int, Status]] = field(default_factory=list)  # (version, new status)


def plan_transition(
    latest: VersionRecord | None,
    new_hash: str,
    change_status: str | None = None,
    status_hint: str | None = None,
) -> Plan:
    """Decide what one newly collected page means for the version history.

    change_status: Firecrawl changeTracking.changeStatus (new|same|changed|removed) or None.
    status_hint:   the extracted document status, if the extractor found one.
    """
    if change_status == "removed":
        if latest and latest.status in LIVE:
            return Plan(Action.WITHDRAW, "page removed", retire=[(latest.version, Status.WITHDRAWN)])
        return Plan(Action.SKIP, "page removed, nothing live")

    if latest and latest.content_hash == new_hash and latest.status in LIVE:
        return Plan(Action.SKIP, "unchanged content")

    hint = Status(status_hint) if status_hint in {s.value for s in Status} else None
    new_status = hint if hint and hint is not Status.CURRENT else Status.CURRENT
    if latest is None:
        return Plan(Action.CREATE, "first version", new_version=1, new_status=new_status)

    retire = [(latest.version, Status.SUPERSEDED)] if latest.status in LIVE else []
    reason = "content changed" if retire else f"reappeared after {latest.status}"
    return Plan(Action.CREATE, reason, latest.version + 1, new_status, retire)


class VersionStore:
    def __init__(self, table: Any, hash_index: str = "by_hash"):
        self.table = table
        self.hash_index = hash_index

    def latest(self, doc_key: str) -> VersionRecord | None:
        resp = self.table.query(
            KeyConditionExpression=Key("doc_key").eq(doc_key), ScanIndexForward=False, Limit=1
        )
        items = resp.get("Items", [])
        return VersionRecord.from_item(items[0]) if items else None

    def history(self, doc_key: str) -> list[VersionRecord]:
        resp = self.table.query(KeyConditionExpression=Key("doc_key").eq(doc_key))
        return [VersionRecord.from_item(i) for i in resp.get("Items", [])]

    def live_duplicate(self, content_hash: str, doc_key: str) -> str | None:
        """Another doc_key whose live version has the same content, if any."""
        resp = self.table.query(
            IndexName=self.hash_index, KeyConditionExpression=Key("content_hash").eq(content_hash)
        )
        for item in resp.get("Items", []):
            if item["doc_key"] != doc_key and item.get("status") in {s.value for s in LIVE}:
                return item["doc_key"]
        return None

    def live_versions(self) -> list[VersionRecord]:
        """Every live version (full scan; used by reconcile, not on the hot path)."""
        records: list[VersionRecord] = []
        kwargs: dict[str, Any] = {}
        while True:
            resp = self.table.scan(**kwargs)
            records += [
                VersionRecord.from_item(i)
                for i in resp.get("Items", [])
                if i.get("status") in {s.value for s in LIVE}
            ]
            if "LastEvaluatedKey" not in resp:
                return records
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def commit(self, plan: Plan, new: VersionRecord | None, doc_key: str) -> None:
        """Apply a plan atomically. Conditions make concurrent writers fail loudly.

        `table.meta.client` is the resource's client, which serializes plain Python
        values itself, so items below are not in DynamoDB JSON.
        """
        client = self.table.meta.client
        name = self.table.name
        ops: list[dict[str, Any]] = []
        if new is not None:
            ops.append(
                {
                    "Put": {
                        "TableName": name,
                        "Item": new.to_item(),
                        "ConditionExpression": "attribute_not_exists(doc_key)",
                    }
                }
            )
        for version, status in plan.retire:
            update = "SET #s = :s, archived_key = :loc"
            values: dict[str, Any] = {":s": str(status), ":draft": "draft", ":current": "current",
                                      ":loc": layout.archive_key(doc_key, version)}
            if new is not None and status is Status.SUPERSEDED:
                update += ", superseded_by = :by"
                values[":by"] = new.version
            ops.append(
                {
                    "Update": {
                        "TableName": name,
                        "Key": {"doc_key": doc_key, "version": version},
                        "UpdateExpression": update,
                        "ConditionExpression": "#s IN (:draft, :current)",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": values,
                    }
                }
            )
        if ops:
            client.transact_write_items(TransactItems=ops)

