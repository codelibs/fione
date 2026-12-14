"""What a dataset was made from and what was made from it, for its page."""

import sqlite3

from fione.projects import service as projects
from fione.projects.service import Dataset


def dataset_lineage(conn: sqlite3.Connection, dataset: Dataset) -> dict:
    """``source`` (``Dataset.source``, its ids as ``{"id", "name"}``; a name is None when the
    dataset or model is deleted), ``made`` (datasets), ``models`` (that learned from
    it, as training or extra data) and ``same`` (other datasets with the same data)."""
    source = dataset.source
    if source is not None:
        names = {d.id: d.name for d in projects.list_datasets(conn, dataset.project_id)}
        model_id = source.get("model_id")
        source = source | {
            "datasets": [{"id": i, "name": names.get(i)} for i in source.get("dataset_ids", [])]
        }
        if model_id is not None:
            row = conn.execute(
                "SELECT name FROM models WHERE id = ? AND project_id = ?",
                (model_id, dataset.project_id),
            ).fetchone()
            source["model"] = {"id": model_id, "name": None if row is None else row["name"]}
    return {
        "source": source,
        "made": projects.datasets_made_from(conn, dataset),
        "models": conn.execute(
            "SELECT id, name FROM models WHERE project_id = ? AND (dataset_id = ? OR EXISTS"
            " (SELECT 1 FROM json_each(extra_dataset_ids_json) WHERE value = ?)) ORDER BY id",
            (dataset.project_id, dataset.id, dataset.id),
        ).fetchall(),
        "same": [] if dataset.digest is None else projects.datasets_with_same_data(conn, dataset),
    }
