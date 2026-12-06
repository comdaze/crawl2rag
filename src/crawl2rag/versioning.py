"""Document versions: pure transition rules plus a DynamoDB store.

Table: partition key doc_key (S), sort key version (N).
GSI `by_hash`: partition key content_hash (S), used for exact-duplicate suppression.

Status lifecycle
  draft | current   a live version (draft when the page says it is a draft)
  superseded        replaced by a newer version of the same doc_key
  withdrawn         the page was removed, or its site left the site list

Each version records when and why it was created (created_at, reason) and, once it leaves
kb/, when and why (status_changed_at, retire_reason).

Change log (optional second table): partition key day (S, YYYY-MM-DD in UTC), sort key sk (S).
One append-only item per lifecycle event (created, updated, reappeared, withdrawn), written in
the same transaction as the version change. A version item is updated in place when it is
retired, so the change log is what keeps "v3 was created on Monday" after v3 is superseded.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Callable

from boto3.dynamodb.conditions import Key

from crawl2rag import layout


class Status(StrEnum):
    DRAFT = "draft"
    CURRENT = "current"
    WITHDRAWN = "withdrawn"
    SUPERSEDED = "superseded"


LIVE = {Status.DRAFT, Status.CURRENT}


class Event(StrEnum):
    CREATED = "created"        # first version of a document
    UPDATED = "updated"        # content changed: a new version superseded the live one
    REAPPEARED = "reappeared"  # a new version after the document was withdrawn
    WITHDRAWN = "withdrawn"    # the live version left kb/ (page removed, site removed)


# Table definitions for tests and the local dry run (the CDK stack mirrors them).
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
CHANGES_TABLE_DEFINITION = {
    "KeySchema": [{"AttributeName": "day", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
    "AttributeDefinitions": [
        {"AttributeName": "day", "AttributeType": "S"},
        {"AttributeName": "sk", "AttributeType": "S"},
    ],
    "BillingMode": "PAY_PER_REQUEST",
}


def utc_now() -> str:
    """ISO 8601 in UTC with milliseconds, e.g. 2026-12-02T08:43:10.123Z (sorts as text)."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def change_sk(at: str, doc_key: str, version: int, event: str) -> str:
    """Sort key of a change log item: time first, so a day's items come back in order."""
    return f"{at}#{doc_key}#v{version:06d}#{event}"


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
    created_at: str | None = None         # ISO 8601 UTC; absent on records older than this field
    status_changed_at: str | None = None  # time of the last status change (creation included)
    reason: str | None = None             # why this version was created
    retire_reason: str | None = None      # why it left kb/ (superseded or withdrawn)
    title: str | None = None
    collector: str | None = None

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
            created_at=item.get("created_at"),
            status_changed_at=item.get("status_changed_at"),
            reason=item.get("reason"),
            retire_reason=item.get("retire_reason"),
            title=item.get("title"),
            collector=item.get("collector"),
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


def event_for(plan: Plan) -> Event | None:
    """The change log event a plan produces (None for SKIP)."""
    if plan.action is Action.WITHDRAW:
        return Event.WITHDRAWN
    if plan.action is Action.CREATE:
        if plan.new_version == 1:
            return Event.CREATED
        return Event.UPDATED if plan.retire else Event.REAPPEARED
    return None


def change_item(event: Event, at: str, doc_key: str, version: int, reason: str,
                previous_version: int | None = None, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    """One change log item. `detail` may carry title, source_url and collector."""
    item: dict[str, Any] = {
        "day": at[:10], "sk": change_sk(at, doc_key, version, str(event)), "at": at,
        "doc_key": doc_key, "site_id": doc_key.split("/", 1)[0], "version": version,
        "event": str(event), "reason": reason,
    }
    if previous_version is not None:
        item["previous_version"] = previous_version
    item.update({k: v for k, v in (detail or {}).items() if k in ("title", "source_url", "collector") and v})
    return item


class VersionStore:
    def __init__(self, table: Any, hash_index: str = "by_hash", changes_table: Any = None,
                 clock: Callable[[], str] = utc_now):
        self.table = table
        self.hash_index = hash_index
        self.changes_table = changes_table  # None: no change log (stacks without it, some tests)
        self.clock = clock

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

    def all_versions(self) -> list[VersionRecord]:
        """Every version (full scan; for reconcile and the backfill, not the hot path)."""
        records: list[VersionRecord] = []
        kwargs: dict[str, Any] = {}
        while True:
            resp = self.table.scan(**kwargs)
            records += [VersionRecord.from_item(i) for i in resp.get("Items", [])]
            if "LastEvaluatedKey" not in resp:
                return records
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def live_versions(self) -> list[VersionRecord]:
        """Every live version (full scan; used by reconcile, not on the hot path)."""
        return [r for r in self.all_versions() if r.status in LIVE]

    def changes(self, day: str) -> list[dict[str, Any]]:
        """Change log items of one UTC day (YYYY-MM-DD), oldest first."""
        if self.changes_table is None:
            return []
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {"KeyConditionExpression": Key("day").eq(day)}
        while True:
            resp = self.changes_table.query(**kwargs)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                return items
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def commit(self, plan: Plan, new: VersionRecord | None, doc_key: str,
               detail: dict[str, Any] | None = None) -> str:
        """Apply a plan atomically, with its change log item. Returns the commit time.

        Conditions make concurrent writers fail loudly. `detail` carries what the change
        log shows besides versions: title, source_url, collector.
        `table.meta.client` is the resource's client, which serializes plain Python
        values itself, so items below are not in DynamoDB JSON.
        """
        client = self.table.meta.client
        name = self.table.name
        now = self.clock()
        ops: list[dict[str, Any]] = []
        if new is not None:
            new.created_at = new.status_changed_at = now
            new.reason = plan.reason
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
            update = "SET #s = :s, archived_key = :loc, status_changed_at = :at, retire_reason = :why"
            values: dict[str, Any] = {":s": str(status), ":draft": "draft", ":current": "current",
                                      ":loc": layout.archive_key(doc_key, version), ":at": now,
                                      ":why": plan.reason}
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
        event = event_for(plan)
        if ops and event is not None and self.changes_table is not None:
            if new is not None:
                version, previous = new.version, (new.version - 1 if new.version > 1 else None)
            else:
                version, previous = plan.retire[0][0], None
            item = change_item(event, now, doc_key, version, plan.reason, previous, detail)
            ops.append({"Put": {"TableName": self.changes_table.name, "Item": item,
                                "ConditionExpression": "attribute_not_exists(sk)"}})
        if ops:
            client.transact_write_items(TransactItems=ops)
        return now
