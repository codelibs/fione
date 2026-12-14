"""Datasets over HTTP: upload, limits, download, preview, profiles, cross-project ids."""

import dataclasses
import gzip
import io
import json

import numpy as np
import pandas as pd
import pytest

from api_helpers import CSV, add_user, bearer, connect, login, upload
from fione.api import routes_datasets
from fione.auth.roles import Role
from fione.data import profile as profile_module
from fione.data.profile import profile_dataset


@pytest.fixture
def owner(client):
    user = add_user(client, "owner")
    return bearer(client, user.id)


@pytest.fixture
def project(client, owner):
    r = client.post("/api/v1/projects", json={"name": "P"}, headers=owner)
    return r.json()["id"]


def base(project):
    return f"/api/v1/projects/{project}/datasets"


def strict_json(text):
    def refuse(constant):
        raise AssertionError(f"non-standard JSON constant {constant}")

    return json.loads(text, parse_constant=refuse)


def stored(client, project):
    conn = connect(client)
    try:
        rows = conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0]
    finally:
        conn.close()
    return rows, client.app.state.storage.list(f"projects/{project}/")


def test_upload_list_get_and_delete(client, owner, project):
    r = upload(client, project, headers=owner)
    assert r.status_code == 201
    record = r.json()
    assert record["name"] == "train" and record["type"] == "train"
    assert (record["n_rows"], record["n_cols"]) == (4, 3)
    assert record["schema"] == [
        {"name": "a", "type": "int64"},
        {"name": "b", "type": "string"},
        {"name": "label", "type": "string"},
    ]
    listing = client.get(base(project), headers=owner).json()
    assert listing == [{k: v for k, v in record.items() if k != "schema"}]
    detail = client.get(f"{base(project)}/{record['id']}", headers=owner)
    assert detail.json() == record
    assert "parquet" not in detail.text and "projects/" not in detail.text  # no storage keys
    assert client.delete(f"{base(project)}/{record['id']}", headers=owner).status_code == 204
    assert stored(client, project) == (0, [])
    assert client.get(f"{base(project)}/{record['id']}", headers=owner).status_code == 404


@pytest.mark.parametrize(
    ("data", "fields", "fragment"),
    [
        ({"name": "x", "type": "other"}, True, "type"),
        ({"name": "  ", "type": "train"}, True, "name"),
        ({"name": "x" * 101, "type": "train"}, True, "name"),
        ({"type": "train"}, True, "name"),
        ({"name": "x", "type": "train"}, False, "file"),
    ],
)
def test_upload_form_validation(client, owner, project, data, fields, fragment):
    part = "file" if fields else "other"
    files = {part: ("d.csv", CSV if fields else b"", "text/csv")}
    r = client.post(base(project), data=data, files=files, headers=owner)
    assert r.status_code == 422
    assert fragment in r.json()["error"]
    assert stored(client, project) == (0, [])


def test_upload_requires_multipart(client, owner, project):
    r = client.post(base(project), json={"name": "x"}, headers=owner)
    assert r.status_code == 415


def test_oversize_upload_is_413_and_leaves_nothing(make_client):
    client = make_client(max_upload_bytes=1000)
    headers = bearer(client, add_user(client, "owner").id)
    project = client.post("/api/v1/projects", json={"name": "P"}, headers=headers).json()["id"]
    r = upload(client, project, b"a\n" + b"1\n" * 600, headers=headers)
    assert r.status_code == 413
    assert r.json() == {"error": "the file exceeds 1000 bytes", "code": "too_large"}
    assert stored(client, project) == (0, [])
    r = upload(client, project, gzip.compress(b"a\n" + b"1\n" * 600), headers=headers)
    assert r.status_code == 413
    assert r.json()["error"] == "the file exceeds 1000 bytes once unpacked"
    assert stored(client, project) == (0, [])


def test_bodies_far_over_the_limit_are_refused_before_authentication(make_client):
    client = make_client(max_upload_bytes=1000)
    big = b"x" * (2 << 20)
    r = upload(client, "any-project", big)  # anonymous: refused on Content-Length alone
    assert r.status_code == 413 and r.json()["code"] == "too_large"

    def chunks():
        for _ in range(3):
            yield b"x" * (1 << 20)

    r = client.post(
        "/api/v1/auth/login", content=chunks(), headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 413  # chunked, no Content-Length: counted as it arrives


def test_json_bodies_are_limited_to_one_mib(client):
    r = client.post(
        "/api/v1/auth/login",
        content=b'{"username": "' + b"a" * (1 << 20) + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 413


def test_a_5mb_upload_is_streamed_to_ingest(client, owner, project, monkeypatch):
    reads = []
    real = routes_datasets.ingest_csv

    class Spy:
        def __init__(self, stream):
            self.stream = stream

        def read(self, size=-1):
            reads.append(size)
            return self.stream.read(size)

    def spying(storage, conn, project_id, name, type, stream, **kwargs):
        return real(storage, conn, project_id, name, type, Spy(stream), **kwargs)

    monkeypatch.setattr(routes_datasets, "ingest_csv", spying)
    rows = b"".join(b"%d,%d,label%d\n" % (i, i * 7, i % 3) for i in range(400_000))
    data = b"a,b,c\n" + rows
    assert len(data) > 5 << 20
    r = upload(client, project, data, headers=owner)
    assert r.status_code == 201 and r.json()["n_rows"] == 400_000
    assert len(reads) > 5
    assert all(0 < size <= 1 << 20 for size in reads)  # chunks, never read() of everything


def test_cp932_csv_upload(client, owner, project):
    data = "名前,値\n山田,1\n佐藤,2\n".encode("cp932")
    r = upload(client, project, data, name="日本語", headers=owner)
    assert r.status_code == 201
    assert [c["name"] for c in r.json()["schema"]] == ["名前", "値"]
    preview = client.get(f"{base(project)}/{r.json()['id']}/preview", headers=owner).json()
    assert preview == {"columns": ["名前", "値"], "rows": [["山田", 1], ["佐藤", 2]]}


@pytest.mark.parametrize(
    ("data", "message"),
    [(b"", "empty file"), (b"a,b\n", "no data rows"), (b"\xff\xfe\x00\x81" * 50, "encoding")],
)
def test_invalid_csv_is_422_with_the_reason(client, owner, project, data, message):
    r = upload(client, project, data, headers=owner)
    assert r.status_code == 422
    assert r.json()["code"] == "invalid_csv" and message in r.json()["error"]
    assert stored(client, project) == (0, [])


def test_download_round_trip(client, owner, project):
    data = 'id,name,score\n1,alice,0.5\n2,ボブ,\n3,"c, d",1.25\n'.encode()
    dataset = upload(client, project, data, name="scores", headers=owner).json()
    r = client.get(f"{base(project)}/{dataset['id']}/download", headers=owner)
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/csv; charset=utf-8"
    assert r.headers["content-disposition"] == (
        "attachment; filename=\"scores.csv\"; filename*=UTF-8''scores.csv"
    )
    pd.testing.assert_frame_equal(pd.read_csv(io.BytesIO(r.content)), pd.read_csv(io.BytesIO(data)))


def test_download_writes_formulas_as_text_for_a_browser_only(client, owner, project):
    dataset = upload(client, project, b"name\n=1+1\n", headers=owner).json()
    url = f"{base(project)}/{dataset['id']}/download"
    assert client.get(url, headers=owner).text.splitlines()[1] == '"=1+1"'
    login(client, "owner")  # the download link of the web pages sends the session cookie
    assert client.get(url).text.splitlines()[1] == '"\'=1+1"'


def test_download_filename_is_header_safe(client, owner, project):
    japanese = upload(client, project, name="売上 データ", headers=owner).json()
    r = client.get(f"{base(project)}/{japanese['id']}/download", headers=owner)
    assert r.headers["content-disposition"] == (
        'attachment; filename="dataset.csv"; '
        "filename*=UTF-8''%E5%A3%B2%E4%B8%8A%20%E3%83%87%E3%83%BC%E3%82%BF.csv"
    )
    hostile = 'evil"\r\nSet-Cookie: x=1;\\.csv'
    record = upload(client, project, name=hostile, headers=owner).json()
    assert record["name"] == hostile.strip()
    r = client.get(f"{base(project)}/{record['id']}/download", headers=owner)
    disposition = r.headers["content-disposition"]
    assert disposition.isascii()
    assert not any(c in disposition for c in "\r\n\\")
    assert disposition.count('"') == 2
    assert disposition.startswith('attachment; filename="evil_Set-Cookie_x_1.csv"; filename*=')
    assert "set-cookie" not in r.headers


def test_preview_is_strict_json(client, owner, project):
    data = (
        b"when,amount,flag,label,count\n"
        b"2024-01-01T10:00:00,1.5,true,a,1\n"
        b",,,,\n"
        b"2024-01-03T00:00:00,2.5,false,c,3\n"
    )
    dataset = upload(client, project, data, headers=owner).json()
    r = client.get(f"{base(project)}/{dataset['id']}/preview?rows=2", headers=owner)
    preview = strict_json(r.text)
    assert preview["columns"] == ["when", "amount", "flag", "label", "count"]
    assert preview["rows"] == [
        ["2024-01-01T10:00:00", 1.5, True, "a", 1],
        [None, None, None, None, None],
    ]
    r = client.get(f"{base(project)}/{dataset['id']}/preview", headers=owner)
    assert len(strict_json(r.text)["rows"]) == 3


def test_profile_for_the_ui_includes_top_values(client, owner, project):
    data = b"x,color,label\n" + b"".join(
        b"%d,%s,%s\n" % (i, [b"red", b"blue"][i % 2], [b"yes", b"no"][i % 3 == 0])
        for i in range(60)
    )
    dataset = upload(client, project, data, headers=owner).json()
    r = client.get(f"{base(project)}/{dataset['id']}/profile?target=label", headers=owner)
    profile = strict_json(r.text)
    assert (profile["n_rows"], profile["sample_rows"], profile["n_cols"]) == (60, 60, 3)
    columns = {c["name"]: c for c in profile["columns"]}
    assert columns["color"]["kind"] == "categorical"
    assert sorted(columns["color"]["top_values"]) == [["blue", 30], ["red", 30]]
    assert isinstance(profile["leak_suspects"], list)
    assert client.get(f"{base(project)}/{dataset['id']}/profile", headers=owner).status_code == 200


def test_profile_says_which_leak_suspects_are_exact(client, owner, project):
    """An exact suspect is unchecked by default in the UI; a score-based one only warns."""
    rng = np.random.default_rng(0)
    label = rng.choice(["yes", "no"], 300)
    frame = pd.DataFrame(
        {
            "copy": label,
            "noisy": (label == "yes") + rng.normal(0, 0.1, 300),
            "x": rng.normal(size=300),
            "label": label,
        }
    )
    data = frame.to_csv(index=False).encode()
    dataset = upload(client, project, data, headers=owner).json()
    r = client.get(f"{base(project)}/{dataset['id']}/profile?target=label", headers=owner)
    suspects = {s["column"]: s for s in strict_json(r.text)["leak_suspects"]}
    assert set(suspects) == {"copy", "noisy"}
    assert (suspects["copy"]["reason"], suspects["copy"]["kind"]) == (
        "identical to target",
        "exact",
    )
    assert (suspects["noisy"]["reason"], suspects["noisy"]["kind"]) == (
        "predicts the target on its own",
        "score",
    )


def test_the_profile_names_the_columns_a_target_may_be_computed_from(client, owner, project):
    rng = np.random.default_rng(0)
    n = 2000
    rate = {(g, t): rng.uniform(1, 90) for g in "abcd" for t in "xyz"}
    frame = pd.DataFrame(
        {
            "category": rng.choice(list("abcd"), n),
            "tier": rng.choice(list("xyz"), n),
            "quantity": rng.integers(1, 500, n).astype(float),
        }
    )
    unit = [rate[g, t] for g, t in zip(frame.category, frame.tier, strict=True)]
    frame["revenue"] = frame.quantity * np.array(unit)
    dataset = upload(client, project, frame.to_csv(index=False).encode(), headers=owner).json()
    url = f"{base(project)}/{dataset['id']}/profile"
    found = client.get(f"{url}?target=revenue", headers=owner).json()["derived"]
    assert found["column"] == "quantity" and found["keys"] == ["category", "tier"]
    assert client.get(url, headers=owner).json()["derived"] is None  # no target, no check


def test_a_derived_target_search_cut_by_its_time_is_not_cached_and_is_not_a_partial_check(
    client, owner, project, monkeypatch
):
    rng = np.random.default_rng(0)
    n = 2000
    frame = pd.DataFrame(
        {
            "category": rng.choice(list("abcd"), n),
            "quantity": rng.integers(1, 500, n).astype(float),
        }
    )
    frame["revenue"] = frame.quantity * frame.category.map(dict(a=3.0, b=9.0, c=20.0, d=70.0))
    dataset = upload(client, project, frame.to_csv(index=False).encode(), headers=owner).json()
    url = f"{base(project)}/{dataset['id']}/profile?target=revenue"
    calls = []
    real = routes_datasets.leak_check

    def spy(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(routes_datasets, "leak_check", spy)
    assert client.get(url, headers=owner).json()["derived"] is not None
    client.get(url, headers=owner)
    assert len(calls) == 1  # kept
    calls.clear()
    monkeypatch.setattr(profile_module, "_DERIVED_SECS", -1.0)
    other = f"{base(project)}/{dataset['id']}/profile?target=quantity"
    for _ in range(2):
        found = client.get(other, headers=owner).json()
        assert found["leak_partial"] is False and found["derived_cut"] is True
    assert len(calls) == 2  # cut: checked again


def test_the_profile_names_the_pair_of_columns_that_fix_the_target_and_a_cut_search_is_not_kept(
    client, owner, project, monkeypatch
):
    rng = np.random.default_rng(0)
    n = 1000
    frame = pd.DataFrame(
        {
            "decision": rng.integers(0, 2, n),
            "decision_other": rng.integers(0, 2, n),
            "x": rng.normal(size=n),
        }
    )
    frame["match"] = frame.decision & frame.decision_other
    dataset = upload(client, project, frame.to_csv(index=False).encode(), headers=owner).json()
    url = f"{base(project)}/{dataset['id']}/profile"
    found = client.get(f"{url}?target=match", headers=owner).json()
    assert found["paired"]["first"] == "decision" and found["paired"]["second"] == "decision_other"
    assert found["paired_cut"] is False
    assert found["products"] == [] and found["products_cut"] is False
    assert client.get(url, headers=owner).json()["paired"] is None  # no target, no check
    calls = []
    real = routes_datasets.leak_check

    def spy(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(routes_datasets, "leak_check", spy)
    monkeypatch.setattr(profile_module, "_PAIRED_SECS", -1.0)
    for _ in range(2):
        cut = client.get(f"{url}?target=decision", headers=owner).json()
        assert cut["paired_cut"] is True and cut["paired"] is None
    assert len(calls) == 2  # cut: checked again


def test_the_profile_names_the_number_columns_whose_product_the_target_is(
    client, owner, project, monkeypatch
):
    rng = np.random.default_rng(0)
    n = 3000
    frame = pd.DataFrame(
        {"area": np.exp(rng.normal(5, 0.8, n)), "unit": np.exp(rng.normal(9, 0.5, n))}
    )
    frame["price"] = (frame.area * frame.unit).round()
    dataset = upload(client, project, frame.to_csv(index=False).encode(), headers=owner).json()
    url = f"{base(project)}/{dataset['id']}/profile?target=price"
    (found,) = client.get(url, headers=owner).json()["products"]
    assert {found["first"], found["second"]} == {"area", "unit"} and found["op"] == "*"
    calls = []
    real = routes_datasets.leak_check

    def spy(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(routes_datasets, "leak_check", spy)
    monkeypatch.setattr(profile_module, "_PRODUCT_SECS", -1.0)
    cut_url = f"{base(project)}/{dataset['id']}/profile?target=area"
    for _ in range(2):
        cut = client.get(cut_url, headers=owner).json()
        assert cut["products_cut"] is True and cut["products"] == []
    assert len(calls) == 2  # cut: checked again


def test_the_profile_leak_check_runs_once_per_dataset_and_target(
    client, owner, project, monkeypatch
):
    """The leak check (up to 3 s) is cached like the UI's; the answer is what an uncached
    profile gives, and a check cut short by its time budget is not kept."""
    rng = np.random.default_rng(1)
    label = rng.choice(["yes", "no"], 300)
    frame = pd.DataFrame({"copy": label, "x": rng.normal(size=300), "label": label})
    dataset = upload(client, project, frame.to_csv(index=False).encode(), headers=owner).json()
    url = f"{base(project)}/{dataset['id']}/profile"
    calls = []
    real = routes_datasets.leak_check

    def spy(*args, partial=False, **kwargs):
        calls.append(args[2])
        found = real(*args, **kwargs)
        return dataclasses.replace(found, partial=True) if partial else found

    monkeypatch.setattr(routes_datasets, "leak_check", spy)
    first = client.get(f"{url}?target=label", headers=owner)
    assert first.status_code == 200
    assert client.get(f"{url}?target=label", headers=owner).json() == first.json()
    client.get(f"{url}?target=x", headers=owner)
    client.get(f"{url}?target=label", headers=owner)
    assert client.get(url, headers=owner).json()["leak_suspects"] == []  # no target, no check
    assert calls == ["label", "x"]
    uncached = profile_dataset(frame.astype({"label": object, "copy": object}), "label")
    assert (
        [(s["column"], s["reason"], s["kind"]) for s in first.json()["leak_suspects"]]
        == [(s.column, s.reason, "exact") for s in uncached.leak_suspects]
        == [("copy", "identical to target", "exact")]
    )
    assert first.json()["leak_partial"] is False
    assert client.get(f"{url}?target=nope", headers=owner).status_code == 422

    calls.clear()
    monkeypatch.setattr(routes_datasets, "leak_check", lambda *a, **k: spy(*a, partial=True, **k))
    for _ in range(2):
        assert client.get(f"{url}?target=copy", headers=owner).json()["leak_partial"] is True
    assert calls == ["copy", "copy"]  # a partial check is computed again


def test_column_profile(client, owner, project):
    data = b"a/b,c\n" + b"".join(b"%d,%d\n" % (i, i % 2) for i in range(30))
    dataset = upload(client, project, data, headers=owner).json()
    url = f"{base(project)}/{dataset['id']}/columns"
    column = strict_json(client.get(f"{url}/a/b", headers=owner).text)
    assert column["name"] == "a/b" and column["kind"] in ("numeric", "id")
    assert column["missing_rate"] == 0.0
    numeric = strict_json(client.get(f"{url}/c", headers=owner).text)
    assert numeric["histogram"] and numeric["stats"]["mean"] == 0.5
    r = client.get(f"{url}/nope", headers=owner)
    assert r.status_code == 404 and r.json()["error"] == "column not found"


def test_dataset_ids_are_checked_against_the_path_project(client, owner, project):
    other = add_user(client, "other")
    other_headers = bearer(client, other.id)
    theirs = client.post("/api/v1/projects", json={"name": "Q"}, headers=other_headers).json()
    dataset = upload(client, theirs["id"], headers=other_headers).json()
    mine = upload(client, project, headers=owner).json()
    for suffix in ("", "/download", "/preview", "/profile", "/columns/a"):
        r = client.get(f"{base(project)}/{dataset['id']}{suffix}", headers=owner)
        assert r.status_code == 404, suffix
    assert client.delete(f"{base(project)}/{dataset['id']}", headers=owner).status_code == 404
    assert client.get(f"{base(theirs['id'])}/{dataset['id']}", headers=other_headers).is_success
    assert client.get(f"{base(project)}/{mine['id']}", headers=other_headers).status_code == 404


def test_viewer_reads_but_cannot_write(client, owner, project):
    viewer = add_user(client, "viewer", Role.VIEWER)
    client.post(
        f"/api/v1/projects/{project}/share",
        json={"username": "viewer", "access": "editor"},
        headers=owner,
    )
    headers = bearer(client, viewer.id)
    dataset = upload(client, project, headers=owner).json()
    assert client.get(f"{base(project)}/{dataset['id']}/preview", headers=headers).is_success
    assert upload(client, project, headers=headers).status_code == 403
    assert client.delete(f"{base(project)}/{dataset['id']}", headers=headers).status_code == 403


def test_upload_reads_a_json_file(client, owner, project):
    data = b'[{"a": 1, "label": "x"}, {"a": 2, "label": "y", "emb": [1, 2]}]'
    r = upload(client, project, data, filename="table.json", headers=owner)
    assert r.status_code == 201, r.text
    assert r.json()["schema"] == [
        {"name": "a", "type": "int64"},
        {"name": "label", "type": "string"},
        {"name": "emb", "type": "string"},
    ]


def test_a_dataset_answers_with_its_fingerprint_and_source(client, owner, project):
    first = upload(client, project, headers=owner).json()
    again = upload(client, project, name="again", headers=owner).json()

    assert len(first["digest"]) == 64 and again["digest"] == first["digest"]
    assert first["source"] is None
    shown = client.get(f"{base(project)}/{first['id']}", headers=owner).json()
    assert (shown["digest"], shown["source"]) == (first["digest"], None)


def test_the_profile_of_a_wide_dataset_samples_fewer_rows(client, owner, project, monkeypatch):
    monkeypatch.setattr(routes_datasets, "PROFILE_CELLS", 2_400)
    text = "a,b,c,d\n" + "1,2,3,4\n" * 900
    dataset = upload(client, project, text.encode(), headers=owner).json()
    profile = client.get(f"{base(project)}/{dataset['id']}/profile", headers=owner).json()
    assert (profile["n_rows"], profile["sample_rows"]) == (900, 600)
