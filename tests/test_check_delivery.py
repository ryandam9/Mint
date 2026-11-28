import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra" / "lambda"))

import check_delivery  # noqa: E402

BUCKET = "mint-test-bucket"
REGION = "ap-southeast-2"
# 2026-11-27 is a Friday; 2026-11-29 a Sunday. 17:30 UTC is 23:00 IST on the 27th.
FRIDAY_NOW = datetime(2026, 11, 27, 17, 30, tzinfo=UTC)
SUNDAY = "2026-11-29"


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        sns = boto3.client("sns", region_name=REGION)
        topic_arn = sns.create_topic(Name="mint-alerts")["TopicArn"]
        sqs = boto3.client("sqs", region_name=REGION)
        queue_url = sqs.create_queue(QueueName="capture")["QueueUrl"]
        queue_arn = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])[
            "Attributes"
        ]["QueueArn"]
        sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=queue_arn)
        monkeypatch.setenv("MINT_BUCKET", BUCKET)
        monkeypatch.setenv("MINT_ALERT_TOPIC_ARN", topic_arn)

        def published() -> list[dict]:
            msgs = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10).get(
                "Messages", []
            )
            return [json.loads(m["Body"]) for m in msgs]

        yield s3, published


def put(s3, key: str, body: dict) -> None:
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(body).encode())


def calendar(s3, holidays=(), extra=()) -> None:
    put(s3, "ref/calendar.json", {"holidays": list(holidays), "extra_sessions": list(extra)})


def test_accepted_email_does_not_alert(aws):
    s3, published = aws
    calendar(s3)
    put(s3, "runs/2026-11-27/email.json", {"status": "accepted", "message_id": "m", "at": "x"})
    result = check_delivery.handler({}, None, now=FRIDAY_NOW)
    assert result["alerted"] is False
    assert published() == []


def test_missing_record_alerts_once_naming_date(aws):
    s3, published = aws
    calendar(s3)
    result = check_delivery.handler({}, None, now=FRIDAY_NOW)
    assert result["alerted"] is True
    msgs = published()
    assert len(msgs) == 1
    assert msgs[0]["Message"] == "Mint: no report delivered for 2026-11-27"


def test_sending_status_alerts(aws):
    s3, published = aws
    calendar(s3)
    put(s3, "runs/2026-11-27/email.json", {"status": "sending", "message_id": None, "at": "x"})
    check_delivery.handler({}, None, now=FRIDAY_NOW)
    assert len(published()) == 1


def test_sunday_is_quiet(aws):
    s3, published = aws
    calendar(s3)
    result = check_delivery.handler({"date": SUNDAY}, None, now=FRIDAY_NOW)
    assert result["alerted"] is False
    assert published() == []


def test_extra_session_on_sunday_is_checked(aws):
    s3, published = aws
    calendar(s3, extra=[SUNDAY])
    check_delivery.handler({"date": SUNDAY}, None, now=FRIDAY_NOW)
    assert len(published()) == 1


def test_holiday_is_quiet(aws):
    s3, published = aws
    calendar(s3, holidays=["2026-11-27"])
    check_delivery.handler({}, None, now=FRIDAY_NOW)
    assert published() == []


def test_missing_calendar_on_weekday_alerts_with_note(aws):
    _, published = aws
    check_delivery.handler({}, None, now=FRIDAY_NOW)
    msgs = published()
    assert len(msgs) == 1
    assert "no report delivered for 2026-11-27" in msgs[0]["Message"]
    assert "calendar missing" in msgs[0]["Message"]


def test_missing_calendar_on_weekend_is_quiet(aws):
    _, published = aws
    check_delivery.handler({"date": SUNDAY}, None, now=FRIDAY_NOW)
    assert published() == []


def test_today_uses_kolkata_not_utc(aws):
    s3, published = aws
    calendar(s3)
    # 20:00 UTC Friday is already 01:30 Saturday in IST: a weekend, so quiet.
    check_delivery.handler({}, None, now=datetime(2026, 11, 27, 20, 0, tzinfo=UTC))
    assert published() == []
