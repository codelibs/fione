"""The rules of a model: a small tree fitted to what it predicts for its training data."""

from fastapi import APIRouter, Request
from fastapi.responses import Response

from fione.api.deps import Conn
from fione.engine.explain import text_sample
from fione.engine.surrogate import MAX_CATEGORIES, surrogate_tree
from fione.predict.batch import check_inputs
from fione.projects import service as projects
from fione.projects.ingest import read_dataset_spread
from fione.projects.service import DatasetNotFound
from fione.web.access import model_in, page
from fione.web.easyml import Refused, refusals
from fione.web.views import render
from fione.web.whatif import _REFUSALS

_WORDS = _REFUSALS | {"explain.failed": "rules.failed", "explain.long_text": "rules.long_text"}
router = APIRouter(include_in_schema=False)

ROWS = 2000  # of the training data, spread over it
# However long the texts: with more rows than a column of categories has values, a text that
# differs from row to row stays left out of the rules.
LEAST_ROWS = MAX_CATEGORIES + 1


@router.get("/projects/{pid}/models/{mid}/rules")
def rules(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    ctx = page(request, conn, pid)
    record = model_in(conn, ctx, mid)
    live = request.app.state.live_models
    found, error = None, None
    try:
        with refusals():
            live.check(record)
            try:
                dataset = projects.get_dataset(conn, record.dataset_id)
            except DatasetNotFound:
                raise Refused("rules.no_data") from None
            with live.use(record) as model:
                columns = list(model.columns)
                base = model.config.base_column  # predicting needs it, even where constant
                read = list(dict.fromkeys([*columns, *([base] if base else [])]))
                names = {name for name, _ in dataset.schema}
                if dataset.project_id != ctx.project.id or not set(read) <= names:
                    raise Refused("rules.no_data")
                rows = read_dataset_spread(
                    request.app.state.storage, dataset, ROWS, read, per_group=ROWS
                )
                picked = text_sample(rows, least=LEAST_ROWS)  # fewer of long texts
                rows = rows.iloc[picked].reset_index(drop=True)
                check_inputs(model, rows)
                predicted = model.predict(rows)
                found = surrogate_tree(rows[columns], predicted, model.classes_ is not None)
            if found is None:
                raise Refused("rules.too_little")
    except Refused as e:
        error = (_WORDS.get(e.key, e.key), e.detail)
    return render(
        request,
        "rules.html",
        ctx.auth,
        status=422 if error else 200,
        ctx=ctx,
        record=record,
        found=found,
        error=error,
    )
