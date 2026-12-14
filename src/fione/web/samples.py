"""Sample data: a project with made-up training data and rows to predict, for a user who has
no data yet. The rows come from a fixed seed; no third-party data and no real persons.

Column names, values and dataset names are in the language of the page the button was on.
"""

import csv
import io
import math
import random

from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from fione import history, i18n
from fione.api.deps import Conn, request_host
from fione.api.errors import ApiError
from fione.api.routes_datasets import ingest_upload
from fione.api.security import origin_matches
from fione.auth.roles import Role
from fione.projects import service as projects
from fione.projects.service import DatasetType
from fione.web.views import UiError, action_auth, language

TRAIN_ROWS = 400
NEW_ROWS = 20

router = APIRouter(include_in_schema=False)


def _members(rng: random.Random, word) -> tuple[list, str]:
    """Whether a member left (yes or no), and the row."""
    months = rng.randint(1, 48)
    visits = rng.randint(0, 20)
    plan, effect = rng.choice((("basic", 0.6), ("standard", 0.0), ("premium", -0.6)))
    questions = rng.randint(0, 5)
    odds = 1.2 - 0.06 * months - 0.22 * visits + 0.7 * questions + effect
    left = "yes" if rng.random() < 1 / (1 + math.exp(-odds)) else "no"
    return [months, visits, word(plan), questions], word(left)


def _drinks(rng: random.Random, word) -> tuple[list, int]:
    """The drinks a shop sold on a day, and the row."""
    temperature = rng.randint(5, 35)
    weather, by_weather = rng.choice((("sunny", 20), ("cloudy", 0), ("rainy", -30)))
    day, by_day = rng.choice((("weekday", 0),) * 5 + (("weekend", 35),) * 2)
    flyers = rng.randrange(0, 201, 10)
    sold = 40 + 3 * temperature + by_weather + by_day + 0.2 * flyers + rng.gauss(0, 10)
    return [temperature, word(weather), word(day), flyers], max(0, round(sold))


# name -> (the columns, the last of which is the one to predict; one row)
EXAMPLES = {
    "members": (("months", "visits", "plan", "questions", "left"), _members),
    "drinks": (("temperature", "weather", "day", "flyers", "sold"), _drinks),
}


def sample_files(example: str, lang: str) -> list[tuple[str, DatasetType, bytes]]:
    """``(dataset name, kind, CSV)`` of the training data and of the rows to predict, which
    lack the column to predict. The same bytes every time."""
    columns, make_row = EXAMPLES[example]

    def word(key: str) -> str:
        return i18n.t(f"sample.value.{key}", lang)

    rng = random.Random(example)
    files = []
    for part, type_, n_rows in (
        ("train", DatasetType.TRAIN, TRAIN_ROWS),
        ("new", DatasetType.TEST, NEW_ROWS),
    ):
        width = len(columns) if type_ == DatasetType.TRAIN else len(columns) - 1
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow([i18n.t(f"sample.column.{c}", lang) for c in columns][:width])
        for _ in range(n_rows):
            inputs, answer = make_row(rng, word)
            writer.writerow([*inputs, answer][:width])
        name = i18n.t(f"sample.{example}.{part}", lang)
        files.append((name, type_, out.getvalue().encode()))
    return files


@router.post("/ui/projects/sample/{example}")
async def create_sample_project(request: Request, conn: Conn, example: str) -> Response:
    """HTMX: create a project holding one example's datasets and go to it."""
    auth = action_auth(request, conn)
    if auth.user.role == Role.VIEWER or not origin_matches(
        request.headers.get("origin"), request_host(request)
    ):
        raise UiError(403, "error.forbidden")
    if example not in EXAMPLES:
        raise UiError(404, "error.not_found")
    lang = language(request)
    project = projects.create_project(conn, auth.user, i18n.t(f"sample.{example}.project", lang))
    history.note_user(request, auth.user, project.id)  # the path names no project
    try:
        for name, type_, data in sample_files(example, lang):
            upload = UploadFile(io.BytesIO(data), filename=f"{name}.csv")
            await ingest_upload(request, conn, project.id, name, type_, upload)
    except BaseException as e:
        # off the event loop: it removes stored files, which may be remote
        await run_in_threadpool(
            projects.delete_project, conn, request.app.state.storage, auth.user, project.id
        )
        if isinstance(e, ApiError):  # over max_upload_bytes
            raise UiError(e.status, "upload.error.too_large") from e
        raise
    return Response(headers={"HX-Redirect": f"/projects/{project.id}"})
