"""Email delivery through Amazon SES v2."""

from __future__ import annotations

import os

import boto3
from botocore.config import Config


def send_email(
    subject: str,
    html: str,
    text: str,
    sender: str,
    recipient: str,
    client=None,
) -> str:
    """Send a multipart email and return the SES MessageId."""
    if client is None:
        client = boto3.client(
            "sesv2",
            region_name=os.environ.get("MINT_REGION", "ap-southeast-2"),
            config=Config(connect_timeout=30, read_timeout=30, retries={"max_attempts": 2}),
        )
    resp = client.send_email(
        FromEmailAddress=sender,
        Destination={"ToAddresses": [recipient]},
        Content={
            "Simple": {
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                "Body": {
                    "Html": {"Data": html, "Charset": "UTF-8"},
                    "Text": {"Data": text, "Charset": "UTF-8"},
                },
            }
        },
    )
    return resp["MessageId"]
