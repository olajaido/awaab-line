from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

from awaab import deadlines as dl
from awaab.aws import DynamoStore, S3PhotoSink, case_from_item, case_to_item
from awaab.sms import RecordingMessenger
from awaab.store import MemoryStore
from awaab.tools import CallTools
from awaab.triage import Severity

FRI = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)


class FakeTable:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.puts = 0

    def get_item(self, Key: dict[str, str]) -> dict[str, Any]:  # noqa: N803 - boto3 names
        item = self.items.get(Key["call_sid"])
        return {"Item": item} if item else {}

    def put_item(self, Item: dict[str, Any], ConditionExpression: str | None = None) -> None:  # noqa: N803
        if ConditionExpression and Item["call_sid"] in self.items:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}}, "PutItem"
            )
        self.puts += 1
        self.items[Item["call_sid"]] = Item

    def query(self, **kw: Any) -> dict[str, Any]:
        rows = sorted(self.items.values(), key=lambda i: i["aware_at"], reverse=True)
        return {"Items": rows[: kw["Limit"]]}


def dynamo(table: FakeTable) -> DynamoStore:
    base = MemoryStore.synthetic()
    store = DynamoStore(
        {
            "landlord": base.landlord,
            "tenancies": [],
            "history": [],
            "contractors": base.contractors,
        },
        table,
    )
    store._tenancies, store._history = base._tenancies, base._history
    return store


async def test_cases_round_trip_and_write_through() -> None:
    table = FakeTable()
    store = dynamo(table)
    t = CallTools(
        call_sid="CAddb",
        caller="+447700900101",
        store=store,
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
        aware_at=FRI,
    )
    await t.run("identify_caller", {})
    await t.run("record_hazard_facts", {"category": "damp_mould", "description": "Mould"})
    await t.run("create_case", {"summary": "Mould by the cot."})
    puts = table.puts
    t.say("caller", "Thanks.")
    assert table.puts > puts  # transcript change written through
    fresh = dynamo(table)  # a new task after a restart
    case = fresh.case_for_call("CAddb")
    assert case is not None and case.severity is Severity.EMERGENCY
    assert case.transcript[-1]["text"] == "Thanks."
    assert fresh.recent_cases(5)[0].reference == case.reference
    item = table.items["CAddb"]
    assert item["expires_at"] > FRI.timestamp() and item["kind"] == "case"


def test_second_put_returns_existing_case() -> None:
    table = FakeTable()
    a, b = dynamo(table), dynamo(table)
    from awaab.store import Case
    from awaab.triage import Category

    def case(summary: str) -> Case:
        return Case(
            reference="AWB-000001",
            call_sid="CAdup",
            tenancy_id=None,
            property_id=None,
            category=Category.DAMP_MOULD,
            severity=Severity.SIGNIFICANT,
            awaab_applies=True,
            human_review=False,
            summary=summary,
            reasons=[],
            aware_at=FRI,
            deadlines={},
        )

    assert a.put_case(case("one")).summary == "one"
    assert b.put_case(case("two")).summary == "one"
    assert case_from_item(case_to_item(case("x"))).summary == "x"


class FakeS3:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def put_object(self, **kw: Any) -> None:
        self.calls.append(kw)


async def test_s3_sink_writes_encrypted_objects() -> None:
    s3 = FakeS3()
    sink = S3PhotoSink("awaab-line-demo-photos", client=s3)
    key = await sink.save("CA1", b"\xff\xd8\xff", "image/jpeg")
    assert key == "photos/CA1/1.jpeg"
    assert s3.calls[0]["ServerSideEncryption"] == "AES256"
    assert s3.calls[0]["ContentType"] == "image/jpeg"
