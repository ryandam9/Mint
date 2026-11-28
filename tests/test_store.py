import boto3
from moto import mock_aws

from mint.store import LocalStore, S3Store


def test_local_store_roundtrip(tmp_path):
    s = LocalStore(tmp_path)
    assert s.read_bytes("a/b.bin") is None
    s.write_bytes("a/b.bin", b"hello")
    assert s.read_bytes("a/b.bin") == b"hello"
    s.write_bytes("a/b.bin", b"x")
    assert s.read_bytes("a/b.bin") == b"x"


@mock_aws
def test_s3_store_roundtrip():
    client = boto3.client("s3", region_name="ap-south-1")
    client.create_bucket(
        Bucket="mint-test-b", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"}
    )
    s = S3Store("mint-test-b", client=client)
    assert s.read_bytes("k/x.json") is None
    s.write_bytes("k/x.json", b"{}", content_type="application/json")
    assert s.read_bytes("k/x.json") == b"{}"
    assert (
        client.head_object(Bucket="mint-test-b", Key="k/x.json")["ContentType"]
        == "application/json"
    )
