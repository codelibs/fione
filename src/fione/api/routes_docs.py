"""The API reference (``/api/docs``): Swagger UI from the app's own static files, with the web
UI's security headers, so that the page loads and runs nothing from elsewhere. It has no inline
script: the page is started by ``static/js/api-docs.js``."""

from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from fione.version import __version__
from fione.web.headers import ui_headers

REDIRECT_PATH = "/api/docs/oauth2-redirect"
router = APIRouter(include_in_schema=False)


def _page(title: str, head: str, body: str) -> HTMLResponse:
    html = (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{escape(title)}</title>\n{head}</head>\n<body>\n{body}</body>\n</html>\n"
    )
    response = HTMLResponse(html)
    ui_headers(response.headers)
    return response


def _asset(request: Request, path: str) -> str:
    root = request.scope.get("root_path", "").rstrip("/")
    return escape(f"{root}/static/{path}?v={__version__}")


@router.get("/api/docs")
def docs(request: Request) -> HTMLResponse:
    root = request.scope.get("root_path", "").rstrip("/")
    head = (
        f'<link rel="stylesheet" href="{_asset(request, "vendor/swagger-ui/swagger-ui.css")}">\n'
        f'<link rel="icon" type="image/svg+xml" href="{_asset(request, "img/favicon.svg")}">\n'
    )
    body = (
        f'<div id="swagger-ui" data-schema="{escape(root + request.app.openapi_url)}"'
        f' data-oauth2-redirect="{escape(root + REDIRECT_PATH)}"></div>\n'
        f'<script src="{_asset(request, "vendor/swagger-ui/swagger-ui-bundle.js")}"></script>\n'
        f'<script src="{_asset(request, "js/api-docs.js")}"></script>\n'
    )
    return _page(f"{request.app.title} - Swagger UI", head, body)


@router.get(REDIRECT_PATH)
def oauth2_redirect(request: Request) -> HTMLResponse:
    script = _asset(request, "vendor/swagger-ui/oauth2-redirect.js")
    return _page("Swagger UI: OAuth2 Redirect", "", f'<script src="{script}"></script>\n')
