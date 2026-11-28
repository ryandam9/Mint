import boto3
from moto import mock_aws

from mint.notify import send_email


@mock_aws
def test_send_email_ses():
    ses = boto3.client("sesv2", region_name="ap-southeast-2")
    ses.create_email_identity(EmailIdentity="from@example.com")
    mid = send_email(
        "Subj · ₹", "<p>hi</p>", "hi", "from@example.com", "to@example.com", client=ses
    )
    assert isinstance(mid, str) and mid


@mock_aws
def test_send_email_default_client(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    ses = boto3.client("sesv2", region_name="ap-southeast-2")
    ses.create_email_identity(EmailIdentity="from@example.com")
    assert send_email("S", "<p>h</p>", "h", "from@example.com", "to@example.com")
