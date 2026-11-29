from __future__ import annotations

import os
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from ..providers import AuthError, ProviderError
from .api import router

STATIC_DIR = Path(__file__).resolve().parent / "static"
COOKIE = "copilot_token"


def normalize_base_path(path: str | None) -> str:
    path = (path or "").strip()
    if not path or path == "/":
        return "/"
    if not path.startswith("/"):
        path = "/" + path
    return path.rstrip("/") + "/"


def create_app(base_path: str | None = None, token: str | None = None) -> FastAPI:
    base = normalize_base_path(base_path)
    token = (token or "").strip() or None

    app = FastAPI(title="Creator Copilot Workbench", docs_url=None, redoc_url=None, openapi_url=None)

    async def verify(request: Request):
        if not token:
            return
        supplied = request.query_params.get("token") or ""
        header = request.headers.get("authorization", "")
        if header.startswith("Bearer "):
            supplied = supplied or header[7:].strip()
        cookie = request.cookies.get(COOKIE, "")
        if supplied and secrets.compare_digest(supplied, token):
            return
        if cookie and secrets.compare_digest(cookie, token):
            return
        raise HTTPException(401, "需要 token（?token=... 登录，或 Authorization: Bearer）")

    app.include_router(router, prefix=f"{base}api", dependencies=[Depends(verify)])

    @app.exception_handler(ValueError)
    async def value_error(request: Request, exc: ValueError):
        raise HTTPException(400, str(exc))

    @app.exception_handler(ProviderError)
    async def provider_error(request: Request, exc: ProviderError):
        raise HTTPException(401 if isinstance(exc, AuthError) else 502, str(exc))

    @app.get(base, response_class=HTMLResponse)
    def index(request: Request):
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        html = html.replace("__BASE__", base).replace("__TOKEN_REQUIRED__", "true" if token else "false")
        return html

    @app.get(f"{base}login")
    def login(request: Request):
        supplied = request.query_params.get("token", "")
        if not token or not supplied or not secrets.compare_digest(supplied, token):
            raise HTTPException(401, "token 错误")
        resp = RedirectResponse(url=base, status_code=303)
        resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
        return resp

    if (STATIC_DIR / "app.js").exists():
        app.mount(f"{base}static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "base": base}

    return app


def serve(host: str, port: int, base_path: str | None = None, workspace: str | None = None, token: str | None = None, log_level: str = "info"):
    import uvicorn

    from .. import config
    from ..db import init_db

    if workspace:
        config.switch_root(workspace)
    config.load_env()
    config.ensure_dirs()
    init_db()
    app = create_app(base_path, token or os.environ.get("COPILOT_WEB_TOKEN"))
    base = normalize_base_path(base_path)
    shown_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print(f"workbench: http://{shown_host}:{port}{base}  (workspace: {config.ROOT})")
    uvicorn.run(app, host=host, port=port, log_level=log_level)
