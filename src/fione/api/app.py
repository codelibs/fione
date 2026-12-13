"""The FastAPI application: state, lifespan, body limits, error handlers, routers and the
web UI (``fione.web``, served outside ``/api``).

A new router is one more entry in ``ROUTERS``; a route that accepts uploads also adds its
path pattern to ``UPLOAD_PATHS`` (a web UI form to ``fione.web.views.UI_UPLOAD_PATHS``; other
requests are limited to ``MAX_BODY_BYTES``).
"""

import asyncio
import logging
import re
import threading
import time
from contextlib import asynccontextmanager, closing

from fastapi import FastAPI, Request
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from fione import db, history
from fione.api import (
    routes_auth,
    routes_datasets,
    routes_explain,
    routes_jobs,
    routes_models,
    routes_modules,
    routes_oauth,
    routes_projects,
    routes_runs,
    routes_system,
    routes_uploads,
    routes_users,
)
from fione.api.deps import UPLOAD_SLACK_BYTES
from fione.api.errors import error_response, install_error_handlers
from fione.api.security import (
    LoginThrottle,
    SessionSigner,
    UploadTokenRedactor,
    ensure_setup_token,
)
from fione.assistant import store as assistant_store
from fione.assistant.provider import LlmMonitor
from fione.assistant.turns import TurnManager
from fione.auth import oauth
from fione.auth import service as auth_service
from fione.config import Settings, get_settings, load_secret
from fione.jobs.runner import JobRunner
from fione.mcp import MAX_CONCURRENT_CALLS as MCP_MAX_CONCURRENT_CALLS
from fione.mcp import mcp_endpoint
from fione.models.live import LiveModels
from fione.storage import open_storage
from fione.version import __version__
from fione.web import views as web
from fione.web.headers import UIHeaders

API_PREFIX = "/api/v1"
DB_FILE = "fione.db"
MAX_BODY_BYTES = 1 << 20

ROUTERS = [
    routes_system.router,
    routes_auth.router,
    routes_users.router,
    routes_projects.router,
    routes_datasets.router,
    routes_jobs.router,
    routes_models.router,
    routes_explain.router,
    routes_modules.router,
    routes_uploads.router,
    routes_runs.router,
]
UPLOAD_PATHS = [
    re.compile(rf"^{API_PREFIX}/projects/[^/]+/datasets$"),
    re.compile(rf"^{API_PREFIX}/uploads/[^/]+$"),  # PUT, a one-time upload URL
    re.compile(rf"^{API_PREFIX}/runs/[^/]+$"),  # POST, the files of a train_and_predict run
    re.compile(rf"^{API_PREFIX}/projects/[^/]+/models/import$"),
    re.compile(rf"^{API_PREFIX}/modules$"),
    *web.UI_UPLOAD_PATHS,  # the web UI's upload forms
]

log = logging.getLogger(__name__)
setup_log = logging.getLogger("fione.setup")
JOIN_MAX_CONCURRENT_SEARCHES = 2  # the Join proposal's link searches at once
# OAuth clients one address may register in a window: registering needs no sign-in
MAX_REGISTRATIONS, REGISTRATION_WINDOW_SECS = 20, 3600
UPLOAD_TOKEN_REDACTOR = UploadTokenRedactor()


class BodyLimit:
    """Refuse request bodies over the limit (413) before they are buffered or spooled.

    FastAPI reads a declared body before it runs dependencies, so this bound applies even to
    requests that authentication will reject. A declared ``Content-Length`` is checked up
    front; the bytes actually received are counted too (chunked bodies, lying headers).
    """

    def __init__(self, app: ASGIApp, upload_limit: int):
        self.app = app
        self.upload_limit = upload_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        upload = scope["method"] in ("POST", "PUT") and any(
            p.match(scope["path"]) for p in UPLOAD_PATHS
        )
        limit = self.upload_limit if upload else MAX_BODY_BYTES
        declared = Headers(scope=scope).get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > limit):
            status, code = (413, "too_large") if declared.isdigit() else (400, "bad_request")
            request = Request(scope)
            if web.wants_html(request):  # a browser's upload form: the UI's error page
                response = (
                    web.too_large_page(request)
                    if status == 413
                    else web.error_page(request, status, "error.generic")
                )
            else:
                response = error_response(status, code, "request body too large or malformed")
            await response(scope, receive, send)
            return
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(413, "request body too large")
            return message

        await self.app(scope, limited_receive, send)


def _announce_setup(settings: Settings, db_path) -> None:
    with closing(db.connect(db_path)) as conn:
        db.migrate(conn)
        if not auth_service.needs_first_admin(conn):
            return
    token, generated = ensure_setup_token(settings)
    if generated:
        setup_log.warning("No administrator exists. Setup token: %s", token)
    else:
        setup_log.warning("No administrator exists. Use the setup token from FIONE_SETUP_TOKEN.")


def _throttle(settings: Settings) -> LoginThrottle:
    return LoginThrottle(
        settings.login_max_failures,
        settings.login_window_secs,
        max_failures_per_ip=settings.login_max_failures_per_ip,
    )


def create_app(settings: Settings | None = None, *, start_runner: bool | None = None) -> FastAPI:
    settings = settings or get_settings()
    run_jobs = settings.runner_enabled if start_runner is None else start_runner
    db_path = settings.data_dir / DB_FILE

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _announce_setup(settings, db_path)
        with closing(db.connect(db_path)) as conn:  # before any turn can start
            assistant_store.fail_interrupted(conn)
        auth_service.warm_up()
        runner = None
        if run_jobs:
            runner = JobRunner(settings, db_path)
            runner.recover_orphans()
            runner.start()
        app.state.runner = runner
        app.state.llm_monitor.start()
        try:
            yield
        finally:
            app.state.turns.shutdown()
            app.state.llm_monitor.stop()
            if runner is not None:
                runner.stop()

    app = FastAPI(
        title="Fione",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        # Under /api with the docs page: outside it, the UI's strict CSP would apply.
        swagger_ui_oauth2_redirect_url="/api/docs/oauth2-redirect",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    secret = load_secret(settings)
    if settings.public_url and oauth.issuer(settings.public_url) is None:
        log.warning(
            "OAuth for MCP is off: it needs an https FIONE_PUBLIC_URL (http only on localhost)."
        )
    app.state.settings = settings
    app.state.db_path = db_path
    app.state.storage = open_storage(settings)
    app.state.secret = secret
    # Models loaded for synchronous explanation requests (one at a time, at most two kept).
    app.state.live_models = LiveModels(app.state.storage, secret)
    app.state.runner = None
    app.state.llm_monitor = LlmMonitor(settings, db_path)
    app.state.turns = TurnManager(db_path, app.state.storage, settings, app.state.llm_monitor)
    app.state.mcp_slots = asyncio.Semaphore(MCP_MAX_CONCURRENT_CALLS)  # tool calls over MCP
    # link searches of the Join proposal (up to 30 s each), across all people
    app.state.join_slots = threading.BoundedSemaphore(JOIN_MAX_CONCURRENT_SEARCHES)
    app.state.started_at = time.monotonic()  # the system page's uptime
    app.state.signer = SessionSigner(secret, settings.session_max_age_secs)
    # Login and password change share one throttle; first-admin token guesses have their own.
    app.state.throttle = _throttle(settings)
    app.state.setup_throttle = _throttle(settings)
    app.state.register_throttle = LoginThrottle(
        MAX_REGISTRATIONS, REGISTRATION_WINDOW_SECS, max_failures_per_ip=MAX_REGISTRATIONS
    )
    install_error_handlers(app)
    # the access log names the request path, and on an upload URL the path is the credential
    logging.getLogger("uvicorn.access").addFilter(UPLOAD_TOKEN_REDACTOR)
    app.add_middleware(
        history.Recorder,
        db_path=db_path,
        retention_days=settings.history_retention_days,
        api_prefix=API_PREFIX,
    )
    app.add_middleware(BodyLimit, upload_limit=settings.max_upload_bytes + UPLOAD_SLACK_BYTES)
    # Outermost, so the UI's security headers are on every non-API response, 413s included.
    app.add_middleware(UIHeaders)
    for router in ROUTERS:
        app.include_router(router, prefix=API_PREFIX)
    app.add_api_route(
        "/mcp",
        mcp_endpoint,
        methods=["POST", "GET", "DELETE"],
        include_in_schema=False,
    )
    app.include_router(routes_oauth.router)
    web.install(app)
    return app
