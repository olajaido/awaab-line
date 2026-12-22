"""AWS-backed case store and photo sink, selected by environment in awaab.server.

Cases live in DynamoDB (one item per call, written through on every change, 30-day TTL);
tenancies, history and contractors stay synthetic and in the image. Photos go to a private S3
bucket. boto3 is synchronous, so calls run in a worker thread to keep the event loop free.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from awaab.store import Case, MemoryStore
from awaab.triage import Category, Severity

CASE_TTL = timedelta(days=30)
MAX_TRACE = 200  # keeps an item well under DynamoDB's 400 KB limit
RECENT_INDEX = "recent"
FOLLOW_UP_INDEX = "followups"  # sparse: only cases with a follow-up still waiting are in it
FOLLOW_UP_KEY = "due"


def case_to_item(case: Case) -> dict[str, Any]:
    doc = asdict(case)
    doc["trace"] = doc["trace"][-MAX_TRACE:]
    item = {
        "call_sid": case.call_sid,
        "kind": "case",
        "aware_at": case.aware_at.isoformat(),
        "expires_at": int((case.aware_at + CASE_TTL).timestamp()),
        "doc": json.dumps(doc, default=str),
    }
    fu = case.follow_up
    if fu and fu.get("status") == "scheduled":
        # UTC ISO strings sort in time order, so the index range key works as a due-time queue.
        item["fu"] = FOLLOW_UP_KEY
        item["fu_due"] = datetime.fromisoformat(fu["due_at"]).astimezone(UTC).isoformat()
    return item


def case_from_item(item: dict[str, Any]) -> Case:
    doc = json.loads(item["doc"])
    doc["category"] = Category(doc["category"])
    doc["severity"] = Severity(doc["severity"])
    doc["aware_at"] = datetime.fromisoformat(doc["aware_at"])
    return Case(**doc)


class DynamoStore(MemoryStore):
    """MemoryStore for the synthetic reference data, DynamoDB for cases."""

    def __init__(self, data: dict[str, Any], table: Any, aliases: dict[str, str] | None = None):
        super().__init__(data, aliases)
        self.table = table

    @classmethod
    def from_env(cls, table_name: str, aliases: dict[str, str] | None = None) -> DynamoStore:
        import boto3

        base = MemoryStore.synthetic()
        data = {
            "landlord": base.landlord,
            "tenancies": [],
            "history": [],
            "contractors": base.contractors,
        }
        store = cls(data, boto3.resource("dynamodb").Table(table_name), aliases)
        store._tenancies, store._history = base._tenancies, base._history
        return store

    def case_for_call(self, call_sid: str) -> Case | None:
        cached = super().case_for_call(call_sid)
        if cached is not None:
            return cached
        item = self.table.get_item(Key={"call_sid": call_sid}).get("Item")
        if item is None:
            return None
        return super().put_case(case_from_item(item))

    def put_case(self, case: Case) -> Case:
        from botocore.exceptions import ClientError

        try:
            self.table.put_item(
                Item=case_to_item(case), ConditionExpression="attribute_not_exists(call_sid)"
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            existing = self.case_for_call(case.call_sid)
            assert existing is not None
            return existing
        return super().put_case(case)

    def save(self, case: Case) -> None:
        self.table.put_item(Item=case_to_item(case))

    def recent_cases(self, limit: int) -> list[Case]:
        resp = self.table.query(
            IndexName=RECENT_INDEX,
            KeyConditionExpression="kind = :k",
            ExpressionAttributeValues={":k": "case"},
            ScanIndexForward=False,
            Limit=limit,
        )
        return [case_from_item(i) for i in resp.get("Items", [])]

    def due_follow_ups(self, now: datetime) -> list[Case]:
        """Query the sparse follow-up index for items due by `now`. No table scan."""
        resp = self.table.query(
            IndexName=FOLLOW_UP_INDEX,
            KeyConditionExpression="fu = :k AND fu_due <= :now",
            ExpressionAttributeValues={
                ":k": FOLLOW_UP_KEY,
                ":now": now.astimezone(UTC).isoformat(),
            },
            Limit=25,
        )
        out = []
        for item in resp.get("Items", []):
            case = self.case_for_call(item["call_sid"]) or case_from_item(item)
            out.append(case)
        return out

    def claim_follow_up(self, case: Case) -> bool:
        """Conditional write, so two tasks (for example during a rolling deploy) can't both
        place the same call. Removing the key also drops the item from the sparse index."""
        from botocore.exceptions import ClientError

        if not super().claim_follow_up(case):
            return False
        try:
            self.table.update_item(
                Key={"call_sid": case.call_sid},
                UpdateExpression="REMOVE fu, fu_due",
                ConditionExpression="fu = :k",
                ExpressionAttributeValues={":k": FOLLOW_UP_KEY},
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            return False
        return True


class S3PhotoSink:
    def __init__(self, bucket: str, client: Any | None = None) -> None:
        if client is None:
            import boto3

            client = boto3.client("s3")
        self.bucket, self.client = bucket, client
        self._count: dict[str, int] = {}

    async def save(self, call_sid: str, data: bytes, media_type: str) -> str:
        n = self._count[call_sid] = self._count.get(call_sid, 0) + 1
        ext = media_type.split("/")[1]
        key = f"photos/{call_sid}/{n}.{ext}"
        await asyncio.to_thread(
            self.client.put_object,
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=media_type,
            ServerSideEncryption="AES256",
        )
        return key
