import io
import os
import stat
import uuid

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from botocore.exceptions import EndpointConnectionError, NoCredentialsError
from botocore.stub import Stubber

from fione.config import Settings
from fione.storage import (
    LocalStorage,
    S3Storage,
    StorageSetupError,
    open_storage,
    prepare_storage,
)

S3_ENV = "FIONE_TEST_S3_ENDPOINT"


def _s3_storage() -> S3Storage:
    if not os.environ.get(S3_ENV):
        pytest.skip(f"{S3_ENV} is not set")
    # A unique key prefix isolates each test inside the shared test bucket.
    storage = S3Storage(
        bucket=os.environ["FIONE_TEST_S3_BUCKET"],
        key_prefix=f"fione-test-{uuid.uuid4().hex}",
        endpoint=os.environ[S3_ENV],
        access_key=os.environ["FIONE_TEST_S3_ACCESS_KEY"],
        secret_key=os.environ["FIONE_TEST_S3_SECRET_KEY"],
    )
    storage.ensure_bucket()
    return storage


@pytest.fixture(params=["local", pytest.param("s3", marks=pytest.mark.s3)])
def storage(request, tmp_path):
    if request.param == "local":
        yield LocalStorage(tmp_path / "objects")
        return
    s = _s3_storage()
    yield s
    # key_prefix is unique to this test, so this only removes its own objects.
    for key in s.list(""):
        s.delete(key)


def test_put_get_round_trip(storage):
    storage.put("a/b.txt", b"hello")
    assert storage.get("a/b.txt") == b"hello"


def test_put_overwrites(storage):
    storage.put("k", b"one")
    storage.put("k", b"two")
    assert storage.get("k") == b"two"


def test_put_stream(storage):
    storage.put("s", io.BytesIO(b"streamed"))
    assert storage.get("s") == b"streamed"


def test_put_large_stream_multipart(storage):
    data = os.urandom(1024) * (20 * 1024)  # 20 MiB, above boto3's multipart threshold
    storage.put("big", io.BytesIO(data))
    assert storage.size("big") == len(data)
    assert storage.get("big") == data


def test_open_read(storage):
    storage.put("o", b"abcdef")
    with storage.open_read("o") as f:
        assert f.read(3) == b"abc"
        assert f.read() == b"def"


def test_exists_and_size(storage):
    storage.put("x/y", b"12345")
    assert storage.exists("x/y")
    assert not storage.exists("x/z")
    assert not storage.exists("x")
    assert storage.size("x/y") == 5


def test_list_returns_only_keys_under_prefix_sorted(storage):
    for key in ("a/2", "a/1", "a/sub/3", "ab/4", "b/5"):
        storage.put(key, b"")
    assert storage.list("a/") == ["a/1", "a/2", "a/sub/3"]
    assert storage.list("a/s") == ["a/sub/3"]  # plain string prefix
    assert storage.list("") == ["a/1", "a/2", "a/sub/3", "ab/4", "b/5"]
    assert storage.list("zzz/") == []


def test_delete(storage):
    storage.put("d", b"x")
    storage.delete("d")
    assert not storage.exists("d")


def test_delete_missing_is_noop(storage):
    storage.delete("never/existed")


def test_delete_prefix_removes_nested_keys_only(storage):
    for key in ("p/1", "p/q/2", "p/q/r/3", "pp/4", "other"):
        storage.put(key, b"")
    storage.delete_prefix("p/")
    assert storage.list("") == ["other", "pp/4"]


@pytest.mark.parametrize("prefix", ["", "p", "p/q", "/"])
def test_delete_prefix_requires_trailing_slash(storage, prefix):
    storage.put("p/q/1", b"x")
    with pytest.raises(ValueError):
        storage.delete_prefix(prefix)
    assert storage.exists("p/q/1")


def test_delete_prefix_does_not_touch_sibling_with_same_leading_chars(storage):
    storage.put("projects/1/a", b"x")
    storage.put("projects/10/a", b"x")
    storage.delete_prefix("projects/1/")
    assert storage.list("") == ["projects/10/a"]


def test_open_read_is_seekable(storage):
    data = bytes(range(256)) * 40
    storage.put("seek", data)
    with storage.open_read("seek") as f:
        assert f.seekable()
        assert f.seek(-10, os.SEEK_END) == len(data) - 10
        assert f.read() == data[-10:]
        assert f.read() == b""
        assert f.seek(0) == 0
        assert f.read(5) == data[:5]
        assert f.tell() == 5
        f.seek(100)
        f.seek(7, os.SEEK_CUR)
        assert f.read(3) == data[107:110]
        assert f.seek(len(data) + 50) == len(data) + 50
        assert f.read() == b""


def test_open_read_empty_object(storage):
    storage.put("empty", b"")
    with storage.open_read("empty") as f:
        assert f.read() == b""
        assert f.seek(0, os.SEEK_END) == 0


def test_open_read_parquet(storage):
    table = pa.table({"x": list(range(1000)), "y": [str(i) for i in range(1000)]})
    buf = io.BytesIO()
    pq.write_table(table, buf)
    storage.put("data/t.parquet", buf.getvalue())
    with storage.open_read("data/t.parquet") as f:
        assert pq.ParquetFile(f).metadata.num_rows == 1000
    with storage.open_read("data/t.parquet") as f:
        assert pq.read_table(f).equals(table)


def test_missing_key_raises_key_error(storage):
    with pytest.raises(KeyError):
        storage.get("nope")
    with pytest.raises(KeyError):
        storage.open_read("nope")
    with pytest.raises(KeyError):
        storage.size("nope")


BAD_KEYS = [
    "",
    ".tmp/x",
    ".TMP/q",
    ".Tmp",
    "/abs",
    "../x",
    "a/../b",
    "a/..",
    "a//b",
    "a/",
    "./a",
    "a/./b",
    "a\\b",
    "a\x00b",
]


@pytest.mark.parametrize("key", BAD_KEYS)
def test_invalid_keys_rejected(storage, key):
    with pytest.raises(ValueError):
        storage.put(key, b"x")
    with pytest.raises(ValueError):
        storage.get(key)
    with pytest.raises(ValueError):
        storage.open_read(key)
    with pytest.raises(ValueError):
        storage.exists(key)
    with pytest.raises(ValueError):
        storage.size(key)
    with pytest.raises(ValueError):
        storage.delete(key)


@pytest.mark.parametrize(
    "prefix", ["/abs", "../x", "a/../b", "a//", "a\\b", "a\x00", ".tmp/", ".TMP", ".Tmp/x"]
)
def test_invalid_prefixes_rejected(storage, prefix):
    with pytest.raises(ValueError):
        storage.list(prefix)
    with pytest.raises(ValueError):
        storage.delete_prefix(prefix)


# -- local backend specifics ---------------------------------------------------


class _FailingStream(io.RawIOBase):
    def __init__(self):
        self._sent = False

    def readable(self):
        return True

    def readinto(self, b):
        if self._sent:
            raise OSError("boom")
        self._sent = True
        b[:4] = b"part"
        return 4


def test_local_failed_put_leaves_no_partial_object(tmp_path):
    s = LocalStorage(tmp_path / "objects")
    s.put("k", b"old")
    with pytest.raises(OSError):
        s.put("k", _FailingStream())
    with pytest.raises(OSError):
        s.put("new", _FailingStream())
    assert s.get("k") == b"old"
    assert s.list("") == ["k"]
    assert not any((tmp_path / "objects" / ".tmp").iterdir())


def test_local_object_mode_follows_umask(tmp_path):
    s = LocalStorage(tmp_path / "objects")
    old = os.umask(0o027)
    try:
        s.put("m", b"x")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "objects" / "m").stat().st_mode) == 0o640


def test_local_delete_prunes_empty_directories(tmp_path):
    s = LocalStorage(tmp_path / "objects")
    s.put("p/q/r/1", b"x")
    s.put("p/keep", b"x")
    s.delete("p/q/r/1")
    assert not (tmp_path / "objects" / "p" / "q").exists()
    assert s.list("") == ["p/keep"]
    s.delete_prefix("p/")
    assert not (tmp_path / "objects" / "p").exists()
    assert (tmp_path / "objects").is_dir()
    s.put("p", b"now a file")
    assert s.get("p") == b"now a file"


def test_local_stays_under_root(tmp_path):
    s = LocalStorage(tmp_path / "objects")
    s.put("a", b"x")
    assert (tmp_path / "objects" / "a").read_bytes() == b"x"
    assert not (tmp_path / "a").exists()


def test_local_get_on_directory_key_raises_key_error(tmp_path):
    s = LocalStorage(tmp_path / "objects")
    s.put("dir/file", b"x")
    with pytest.raises(KeyError):
        s.get("dir")
    with pytest.raises(KeyError):
        s.get("dir/file/deeper")


def test_local_delete_on_directory_key_is_noop(tmp_path):
    s = LocalStorage(tmp_path / "objects")
    s.put("dir/file", b"x")
    s.delete("dir")
    assert s.get("dir/file") == b"x"


@pytest.mark.s3
def test_s3_delete_prefix_batches(monkeypatch):
    s = _s3_storage()
    monkeypatch.setattr("fione.storage.s3._DELETE_BATCH", 3)
    for i in range(10):
        s.put(f"b/{i}", b"x")
    s.put("keep", b"x")
    s.delete_prefix("b/")
    assert s.list("") == ["keep"]
    s.delete("keep")


# -- open_storage ----------------------------------------------------------------


def test_open_storage_file_url(tmp_path):
    s = open_storage(Settings(data_dir=tmp_path, storage_url=(tmp_path / "o").as_uri()))
    assert isinstance(s, LocalStorage)
    s.put("k", b"v")
    assert (tmp_path / "o" / "k").read_bytes() == b"v"


def test_open_storage_default_url_is_under_data_dir(tmp_path):
    s = open_storage(Settings(data_dir=tmp_path))
    assert isinstance(s, LocalStorage)
    s.put("k", b"v")
    assert (tmp_path / "objects" / "k").read_bytes() == b"v"


def test_open_storage_s3_url(tmp_path):
    s = open_storage(
        Settings(
            data_dir=tmp_path,
            storage_url="s3://my-bucket/some/prefix",
            s3_endpoint="http://localhost:1",
            s3_access_key="k",
            s3_secret_key="s",
        )
    )
    assert isinstance(s, S3Storage)
    assert s.bucket == "my-bucket"
    assert s.key_prefix == "some/prefix"


@pytest.mark.parametrize(
    "url", ["ftp://host/x", "/plain/path", "file://host/x", "s3://", "s3:///prefix-only"]
)
def test_open_storage_rejects_bad_urls(tmp_path, url):
    with pytest.raises(ValueError):
        open_storage(Settings(data_dir=tmp_path, storage_url=url))


# -- prepare_storage --------------------------------------------------------------


def _s3_settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        storage_url="s3://my-bucket",
        s3_endpoint="http://s3.invalid:9000",
        s3_access_key="access-key-value",
        s3_secret_key="secret-key-value",
    )


def test_prepare_storage_creates_missing_bucket(tmp_path, monkeypatch):
    storage = open_storage(_s3_settings(tmp_path))
    stubber = Stubber(storage._client)
    stubber.add_client_error("head_bucket", "404", http_status_code=404)
    stubber.add_response("create_bucket", {}, {"Bucket": "my-bucket"})
    monkeypatch.setattr("fione.storage.open_storage", lambda settings: storage)
    with stubber:
        prepare_storage(_s3_settings(tmp_path))
    stubber.assert_no_pending_responses()


def test_prepare_storage_leaves_an_existing_bucket(tmp_path, monkeypatch):
    storage = open_storage(_s3_settings(tmp_path))
    stubber = Stubber(storage._client)
    stubber.add_response("head_bucket", {}, {"Bucket": "my-bucket"})  # no create_bucket after it
    monkeypatch.setattr("fione.storage.open_storage", lambda settings: storage)
    with stubber:
        prepare_storage(_s3_settings(tmp_path))
    stubber.assert_no_pending_responses()


def test_prepare_storage_forbidden_names_the_credentials(tmp_path, monkeypatch):
    storage = open_storage(_s3_settings(tmp_path))
    stubber = Stubber(storage._client)
    stubber.add_client_error("head_bucket", "403", "Forbidden", http_status_code=403)
    monkeypatch.setattr("fione.storage.open_storage", lambda settings: storage)
    with stubber, pytest.raises(StorageSetupError) as exc:
        prepare_storage(_s3_settings(tmp_path))
    message = str(exc.value)
    assert "my-bucket" in message
    assert "http://s3.invalid:9000" in message
    assert "403" in message
    assert "FIONE_S3_ACCESS_KEY" in message and "FIONE_S3_SECRET_KEY" in message
    assert "access-key-value" not in message and "secret-key-value" not in message


def test_prepare_storage_unreachable_endpoint_names_the_endpoint(tmp_path, monkeypatch):
    storage = open_storage(_s3_settings(tmp_path))

    def refuse(**kwargs):
        raise EndpointConnectionError(endpoint_url="http://s3.invalid:9000/my-bucket")

    monkeypatch.setattr(storage._client, "head_bucket", refuse)
    monkeypatch.setattr("fione.storage.open_storage", lambda settings: storage)
    with pytest.raises(StorageSetupError) as exc:
        prepare_storage(_s3_settings(tmp_path))
    message = str(exc.value)
    assert "my-bucket" in message
    assert "could not reach" in message
    assert "FIONE_S3_ENDPOINT" in message
    assert "FIONE_S3_SECRET_KEY" not in message
    assert "secret-key-value" not in message


def test_prepare_storage_other_answer_names_the_url_endpoint_and_region(tmp_path, monkeypatch):
    storage = open_storage(_s3_settings(tmp_path))
    stubber = Stubber(storage._client)
    stubber.add_client_error("head_bucket", "400", "Bad Request", http_status_code=400)
    monkeypatch.setattr("fione.storage.open_storage", lambda settings: storage)
    with stubber, pytest.raises(StorageSetupError) as exc:
        prepare_storage(_s3_settings(tmp_path))
    message = str(exc.value)
    assert "HTTP 400" in message
    assert "FIONE_STORAGE_URL" in message and "FIONE_S3_REGION" in message
    assert "FIONE_S3_SECRET_KEY" not in message and "secret-key-value" not in message


def test_prepare_storage_other_botocore_failure_names_every_setting(tmp_path, monkeypatch):
    storage = open_storage(_s3_settings(tmp_path))

    def fail(**kwargs):
        raise NoCredentialsError()

    monkeypatch.setattr(storage._client, "head_bucket", fail)
    monkeypatch.setattr("fione.storage.open_storage", lambda settings: storage)
    with pytest.raises(StorageSetupError) as exc:
        prepare_storage(_s3_settings(tmp_path))
    message = str(exc.value)
    assert "Unable to locate credentials" in message
    assert "FIONE_S3_ACCESS_KEY / FIONE_S3_SECRET_KEY" in message
    assert "secret-key-value" not in message


def test_prepare_storage_local_is_a_no_op(tmp_path):
    prepare_storage(Settings(data_dir=tmp_path))
