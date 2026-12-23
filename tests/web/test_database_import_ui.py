"""Importing from a database in the web UI: the form next to the upload, and its job page."""

from contextlib import closing

from api_helpers import add_user, connect, login
from database_fakes import HOST, SECRET, USER, connections
from fione.auth.roles import ProjectAccess, Role
from fione.jobs import store
from fione.projects import service as projects


def world(client):
    owner = add_user(client, "ed", Role.EDITOR)
    add_user(client, "vi", Role.EDITOR)
    with closing(connect(client)) as conn:
        project = projects.create_project(conn, owner, "P").id
        projects.share_project(conn, owner, project, "vi", ProjectAccess.VIEWER)
    return project


def test_without_connections_there_is_no_form(make_client):
    client = make_client()
    project = world(client)
    login(client, "ed")
    for path in ("datasets", "upload"):
        page = client.get(f"/projects/{project}/{path}")
        assert page.status_code == 200 and "database" not in page.text


def test_the_form_queues_a_job_and_shows_it(make_client):
    client = make_client(database_connections=connections())
    project = world(client)
    csrf = login(client, "ed")
    base = f"/projects/{project}"
    page = client.get(f"{base}/datasets?import=database")
    assert 'id="database-import" open' in page.text and 'value="sales"' in page.text
    assert not any(value in page.text for value in (SECRET, HOST, USER))
    assert f"{base}/datasets?import=database" in client.get(f"{base}/upload").text
    form = {
        "csrf_token": csrf,
        "connection": "shop",
        "query": "SELECT * FROM <t>",
        "name": "may",
        "kind": "test",
    }
    url = f"{base}/datasets/database"
    r = client.post(url, data=form, follow_redirects=False)
    assert r.status_code == 303, r.text
    with closing(connect(client)) as conn:
        (job,) = store.list_jobs(conn, project)
    assert job.payload == {
        "connection": "shop",
        "query": "SELECT * FROM <t>",
        "name": "may",
        "type": "test",
    }
    assert r.headers["location"] == f"{base}/jobs/{job.id}"
    shown = client.get(r.headers["location"])
    assert "Importing from the database" in shown.text and "database_import" not in shown.text
    assert "Database import" in client.get(f"{base}/jobs").text
    assert "Database import" in client.get(base).text

    refused = client.post(url, data=form | {"query": "DELETE FROM <t>"})
    assert refused.status_code == 422
    assert "Write one SELECT statement" in refused.text
    assert "DELETE FROM &lt;t&gt;" in refused.text and 'value="may"' in refused.text
    assert client.post(url, data=form | {"csrf_token": "no"}).status_code == 403
    csrf = login(client, "vi")
    assert "database-import" not in client.get(f"{base}/datasets").text
    assert client.post(url, data=form | {"csrf_token": csrf}).status_code == 403
    with closing(connect(client)) as conn:
        assert len(store.list_jobs(conn, project)) == 1


def test_a_finished_import_leads_to_the_data(make_client):
    client = make_client(database_connections=connections())
    project = world(client)
    login(client, "ed")
    with closing(connect(client)) as conn:
        ids = []
        for type_ in ("train", "test"):
            job = store.enqueue(conn, "database_import", project, 1, {"type": type_})
            store.claim_job(conn, job.id, "t")
            store.finish_job(conn, job.id, store.JobStatus.DONE, result={"dataset_id": 9})
            ids.append(job.id)
    for job_id, next_url in zip(ids, ("datasets/9/analyze", "datasets/9"), strict=True):
        page = client.get(f"/projects/{project}/jobs/{job_id}")
        assert f'href="/projects/{project}/{next_url}"' in page.text


def test_a_line_break_in_a_query_counts_once(make_client):
    client = make_client(database_connections=connections())
    project = world(client)
    csrf = login(client, "ed")
    form = {"csrf_token": csrf, "connection": "shop", "name": "may", "kind": "test"}
    form["query"] = "SELECT 1\r\nFROM t"  # as a browser sends the two lines of the field
    r = client.post(f"/projects/{project}/datasets/database", data=form, follow_redirects=False)
    assert r.status_code == 303, r.text
    with closing(connect(client)) as conn:
        (job,) = store.list_jobs(conn, project)
    assert job.payload["query"] == "SELECT 1\nFROM t"
