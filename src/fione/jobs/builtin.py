"""Imports the built-in handler modules so that they register; every worker loads this."""

from fione.jobs import (  # noqa: F401
    automl_handler,
    batch_predict_handler,
    database_import_handler,
    explain_handler,
    export_handler,
    images_handler,
    module_handler,
)
