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


def _bucket():
    client = boto3.client("s3", region_name="ap-south-1")
    client.create_bucket(
        Bucket="mint-test-b", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"}
    )
    return client


def _check_conditionals(s):
    assert s.read_with_etag("runs/x/lock.json") == (None, None)
    assert s.create_if_absent("runs/x/lock.json", b"a") is True
    assert s.create_if_absent("runs/x/lock.json", b"b") is False
    assert s.read_bytes("runs/x/lock.json") == b"a"

    assert s.put_if_match("current.json", b"v1", None) is True
    assert s.put_if_match("current.json", b"v1b", None) is False  # exists already
    data, etag = s.read_with_etag("current.json")
    assert data == b"v1" and etag
    assert s.put_if_match("current.json", b"v2", "stale-etag") is False
    assert s.read_bytes("current.json") == b"v1"
    assert s.put_if_match("current.json", b"v2", etag) is True
    data2, etag2 = s.read_with_etag("current.json")
    assert data2 == b"v2" and etag2 != etag
    assert s.put_if_match("current.json", b"v3", etag) is False  # old etag no longer matches

    s.delete("runs/x/lock.json")
    assert s.read_bytes("runs/x/lock.json") is None
    s.delete("runs/x/lock.json")  # deleting a missing key is a no-op
    assert s.create_if_absent("runs/x/lock.json", b"c") is True


def test_local_store_conditional_writes(tmp_path):
    _check_conditionals(LocalStore(tmp_path))


@mock_aws
def test_s3_store_conditional_writes():
    _check_conditionals(S3Store("mint-test-b", client=_bucket()))


def test_s3_store_default_client_has_timeouts(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-2")
    cfg = S3Store("mint-test-b")._client.meta.config
    assert cfg.connect_timeout == 30 and cfg.read_timeout == 30
    assert cfg.retries["total_max_attempts"] == 3  # botocore: max_attempts=2 retries + 1


def _check_listing(s):
    assert s.list_keys("snapshots/") == []
    for k in ("snapshots/2026-11-25/a/h.parquet", "snapshots/2026-11-26/b/h.parquet", "x/y"):
        s.write_bytes(k, b"1")
    assert s.list_keys("snapshots/") == [
        "snapshots/2026-11-25/a/h.parquet",
        "snapshots/2026-11-26/b/h.parquet",
    ]


def test_local_store_list_keys(tmp_path):
    s = LocalStore(tmp_path)
    _check_listing(s)
    (tmp_path / "snapshots" / "2026-11-25" / "a" / ".tmp").write_bytes(b"")
    assert len(s.list_keys("snapshots/")) == 2  # dotfiles (temp files) are not keys


@mock_aws
def test_s3_store_list_keys_paginates():
    s = S3Store("mint-test-b", client=_bucket())
    _check_listing(s)
    for i in range(1005):
        s.write_bytes(f"many/{i:05d}", b"")
    assert len(s.list_keys("many/")) == 1005
