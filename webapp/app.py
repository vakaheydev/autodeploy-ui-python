"""FastAPI application factory and bundled React delivery."""
from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from core.env_manager import EnvManager
from core.logging_setup import configure_logging
from webapp import __version__
from webapp.api import router
from webapp.ai_api import router as ai_router
from webapp.ai_service import WebAIService
from webapp.container import ApplicationContainer
from webapp.extensions import SERVICE_PROVIDER_KEY, TICKET_PROVIDER_KEY
from webapp.mcp_server import router as mcp_router
from webapp.settings import WebSettings


def _service_modules(settings: WebSettings) -> tuple[str, ...]:
    values = EnvManager(settings.env_file).load()
    modules = set()
    for key in (SERVICE_PROVIDER_KEY, TICKET_PROVIDER_KEY):
        module, separator, _ = values.get(key, "").strip().partition(":")
        if module and separator:
            modules.add(module)
            modules.add(module.partition(".")[0] + ".integrations")
    return tuple(sorted(modules))


def _secure_response(response, path: str):  # noqa: ANN001
    """Apply the same browser policy to API errors, assets and normal replies."""
    response.headers["x-content-type-options"] = "nosniff"
    response.headers["x-frame-options"] = "DENY"
    response.headers["referrer-policy"] = "no-referrer"
    response.headers["permissions-policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["content-security-policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-src http://127.0.0.1:*; "
        "frame-ancestors 'none'; base-uri 'self'"
    )
    if path == "/" or path.endswith("index.html"):
        response.headers["cache-control"] = "no-cache"
    elif path.startswith("/assets/"):
        response.headers["cache-control"] = "public, max-age=31536000, immutable"
    return response


def create_app(
    settings: WebSettings | None = None,
    *,
    container_factory: Callable[[WebSettings], ApplicationContainer] = ApplicationContainer,
) -> FastAPI:
    runtime_settings = settings or WebSettings.load()
    configure_logging(
        runtime_settings.log_dir,
        opencode_level=runtime_settings.opencode_log_level,
        service_modules=_service_modules(runtime_settings),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.container = container_factory(runtime_settings)
        app.state.container.ai = WebAIService(app.state.container)
        if runtime_settings.auto_connect_opencode:
            app.state.container.opencode_manager.connect_async()
        try:
            yield
        finally:
            app.state.container.ai.close()
            app.state.container.opencode_manager.stop()

    app = FastAPI(
        title="Gravitee AutoDeploy API",
        version=__version__,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.version = __version__
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
    )

    @app.middleware("http")
    async def security_and_limits(request: Request, call_next):
        request_id = request.headers.get("x-request-id", "")[:100] or uuid.uuid4().hex
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                too_large = int(content_length) > runtime_settings.max_request_bytes
            except ValueError:
                too_large = True
            if too_large:
                response = JSONResponse(
                    status_code=413,
                    content={"error": {"code": "request_too_large", "message": "Request body слишком большой"}},
                    headers={"x-request-id": request_id},
                )
                return _secure_response(response, request.url.path)
        origin = request.headers.get("origin")
        if origin:
            allowed = {
                f"http://127.0.0.1:{runtime_settings.port}",
                f"http://localhost:{runtime_settings.port}",
            }
            # TestClient и reverse local port могут передать текущий Host.
            allowed.add(f"http://{request.headers.get('host', '')}")
            if origin.rstrip("/") not in allowed:
                response = JSONResponse(
                    status_code=403,
                    content={"error": {"code": "origin_rejected", "message": "Недоверенный Origin"}},
                    headers={"x-request-id": request_id},
                )
                return _secure_response(response, request.url.path)

        # Content-Length is only a hint.  Read bounded request streams so a
        # chunked/local API client cannot bypass the configured memory limit.
        if request.method in {"POST", "PUT", "PATCH"}:
            chunks: list[bytes] = []
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > runtime_settings.max_request_bytes:
                    response = JSONResponse(
                        status_code=413,
                        content={"error": {
                            "code": "request_too_large",
                            "message": "Request body слишком большой",
                        }},
                        headers={"x-request-id": request_id},
                    )
                    return _secure_response(response, request.url.path)
                chunks.append(chunk)
            # Starlette checks this cache before reporting a consumed stream.
            request._body = b"".join(chunks)  # type: ignore[attr-defined]
        response = await call_next(request)
        response.headers["x-request-id"] = request_id
        return _secure_response(response, request.url.path)

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(_request: Request, exc: RequestValidationError):
        if _request.url.path == "/api/v1/opencode/authenticate":
            return JSONResponse(
                status_code=422,
                content={"detail": "Введите пароль OpenCode (от 1 до 4096 символов)."},
            )
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "request_validation",
                    "message": "Некорректные параметры запроса",
                    "details": json.loads(json.dumps(exc.errors(), default=str)),
                }
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_error(_request: Request, exc: Exception):
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "internal_error",
                    "message": "Внутренняя ошибка сервера.",
                }
            },
        )

    app.include_router(router)
    app.include_router(ai_router)
    app.include_router(mcp_router)

    static_dir = runtime_settings.static_dir
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith("api/"):
            return JSONResponse(status_code=404, content={"error": {"code": "not_found", "message": "API endpoint не найден"}})
        index = static_dir / "index.html"
        if not index.is_file():
            return PlainTextResponse(
                "Frontend ещё не собран. Выполните scripts/build_web.py.",
                status_code=503,
            )
        return FileResponse(index)

    return app
