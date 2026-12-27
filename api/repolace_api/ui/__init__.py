"""The web UI: server-rendered Jinja2 + HTMX + plain CSS, served same-origin by the API app.

`mount_ui(app)` is the one entry point, so `main.py` and the tests wire the
pages, the static files, the headers and the HTML error pages identically.
"""

from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.staticfiles import StaticFiles

from repolace_api.config import UiSettings
from repolace_api.traces import TraceReader
from repolace_api.ui.router import env, error_page, redirect_root, router
from repolace_api.ui.security import SECURITY_HEADERS, UiSecurityMiddleware, is_ui_path, parse_allowed_hosts

STATIC_DIR = Path(__file__).parent / "static"


class UiStaticFiles(StaticFiles):
    """Fonts never change under one URL, so they are cached forever; the rest revalidates."""

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            immutable = path.startswith("fonts/") and path.endswith(".woff2")
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "no-cache"
        return response


SIGN_IN = "/auth/github/login"


def _to_sign_in(request: Request) -> Response:
    """A signed-out (or stale) request for a `/ui` route: send the browser through sign-in and back.

    A page GET gets a 303 carrying the page as `next`. An htmx request gets a 401 with `HX-Redirect`,
    because a redirect inside an XHR would end at github.com and fail; htmx then navigates the whole
    window. Anything else (the enqueue POST) gets the 303 with no `next`. `next` is checked again,
    and narrowed to `/ui/` paths, by the sign-in route itself.
    """
    if request.headers.get("hx-request") == "true":
        current = urlsplit(request.headers.get("hx-current-url", ""))
        target = current.path + (f"?{current.query}" if current.query else "")
        return Response(status_code=401, headers={"HX-Redirect": f"{SIGN_IN}?{urlencode({'next': target})}"})
    if request.method == "GET":
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"{SIGN_IN}?{urlencode({'next': target})}", status_code=303)
    return RedirectResponse(SIGN_IN, status_code=303)


def mount_ui(app: FastAPI, allowed_hosts: str | list[str] | None = None) -> None:
    """Wire the pages, static files, host allowlist, headers and HTML error pages into `app`.

    `allowed_hosts` defaults to the `UI_ALLOWED_HOSTS` setting (localhost only if unset).
    The header and footer link to the website at `UI_SITE_URL`; the template environment is
    module-wide, so the last app mounted decides it.
    """
    settings = UiSettings()
    env.globals["site_url"] = settings.ui_site_url
    hosts = parse_allowed_hosts(allowed_hosts if allowed_hosts is not None else settings.ui_allowed_hosts)
    app.state.ui_allowed_hosts = hosts
    app.state.trace_reader = TraceReader(settings.tempo_url, settings.tempo_token.strip()) if settings.tempo_url else None
    app.include_router(router)
    app.mount("/ui/static", UiStaticFiles(directory=STATIC_DIR), name="ui-static")
    app.add_middleware(UiSecurityMiddleware, hosts=hosts)
    app.add_api_route("/", redirect_root, include_in_schema=False)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if is_ui_path(request.url.path):
            if exc.status_code == 401:
                return _to_sign_in(request)
            return error_page(exc.status_code, str(exc.detail))
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> Response:
        if is_ui_path(request.url.path):
            return error_page(404, "Not found.")
        return await request_validation_exception_handler(request, exc)


    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> Response:
        # Runs in Starlette's outermost layer, outside the middleware, so the headers are set here.
        # The exception itself is logged by uvicorn; nothing from it reaches the page.
        if is_ui_path(request.url.path):
            response = error_page(500, "Something went wrong. See the server log.")
            response.headers.update(SECURITY_HEADERS)
            return response
        return PlainTextResponse("Internal Server Error", status_code=500)


__all__ = ["STATIC_DIR", "mount_ui"]
