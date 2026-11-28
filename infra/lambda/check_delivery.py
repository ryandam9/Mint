"""Missed-report check: alert if a session day ended with no accepted email.

Standalone on purpose (stdlib + boto3 only) so it can be zipped on its own.
It does not import the mint package, so the session rule is re-implemented
here: a session is a weekday that is not a holiday, or any date listed in
`extra_sessions` of `ref/calendar.json`.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

IST = ZoneInfo("Asia/Kolkata")
CALENDAR_KEY = "ref/calendar.json"


def _read_json(s3, bucket: str, key: str) -> dict | None:
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise
    return json.loads(body)


def _is_session(day: date, calendar: dict | None) -> bool:
    iso = day.isoformat()
    if calendar is None:
        return day.weekday() < 5
    if iso in calendar.get("extra_sessions", []):
        return True
    return day.weekday() < 5 and iso not in calendar.get("holidays", [])


def handler(event, context, *, now: datetime | None = None, s3=None, sns=None) -> dict:
    """Entry point. `now`, `s3` and `sns` are injectable for tests."""
    event = event or {}
    bucket = os.environ["MINT_BUCKET"]
    topic_arn = os.environ["MINT_ALERT_TOPIC_ARN"]
    s3 = s3 or boto3.client("s3")
    sns = sns or boto3.client("sns")

    if event.get("date"):
        day = date.fromisoformat(event["date"])
    else:
        day = (now or datetime.now(UTC)).astimezone(IST).date()
    iso = day.isoformat()

    calendar = _read_json(s3, bucket, CALENDAR_KEY)
    if not _is_session(day, calendar):
        return {"date": iso, "session": False, "alerted": False}

    record = _read_json(s3, bucket, f"runs/{iso}/email.json")
    if record is not None and record.get("status") == "accepted":
        return {"date": iso, "session": True, "alerted": False}

    message = f"Mint: no report delivered for {iso}"
    if calendar is None:
        message += " (calendar missing: treated weekdays as sessions)"
    sns.publish(TopicArn=topic_arn, Subject=f"Mint: missed report {iso}", Message=message)
    return {"date": iso, "session": True, "alerted": True}
