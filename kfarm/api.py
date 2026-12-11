"""Compose the FastAPI application and manage coordinator startup and shutdown."""

import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg import OperationalError
from psycopg.conninfo import conninfo_to_dict

from . import broker, scheduler
from .auth import HASHER as HASHER
from .config import lab
from .db import connect, migrate
from .domain import origin
from .kinescope import Kinescope
from .public_kinescope import PublicKinescope
from .routes import accounts, agents, catalog, jobs, status, workers


LOG = logging.getLogger("kfarm")
FRONTEND = Path(__file__).parent / "frontend"


def scheduler_loop(stop):
    while not stop.is_set():
        try:
            with connect() as db:
                scheduler.tick(db)
        except Exception as error:
            LOG.warning("scheduler_unavailable %s", type(error).__name__)
        stop.wait(0.7)


@asynccontextmanager
async def lifespan(app):
    app.state.public_origin = origin(os.environ["PUBLIC_ORIGIN"], allow_http=lab() or os.getenv("KFARM_HTTP") == "1")
    app.state.catalog_origin = origin(os.environ["CATALOG_ORIGIN"], allow_http=lab())
    if not lab() and os.getenv("KFARM_PRIVATE_STACK") != "1" and conninfo_to_dict(os.environ["DATABASE_URL"]).get("sslmode") != "verify-full":
        raise ValueError("Для PostgreSQL требуется sslmode=verify-full")
    if not 1 <= int(os.getenv("GLOBAL_RPS", "25")) <= 500:
        raise ValueError("GLOBAL_RPS должен быть в диапазоне от 1 до 500")
    owner = os.getenv("KINESCOPE_OWNER")
    scope = os.getenv("KFARM_PUBLIC_ID_SCOPE")
    app.state.kinescope = None
    if owner and (scope or os.getenv("KFARM_PUBLIC_NUMERIC") == "1"):
        app.state.kinescope = PublicKinescope(owner, scope, os.getenv("KFARM_PUBLIC_HLS") == "1")
    elif owner:
        app.state.kinescope = Kinescope(owner, os.environ["KINESCOPE_TOKEN_FILE"],
                                       os.environ["KINESCOPE_ID_MAP"], os.environ["KINESCOPE_PROJECT"])
    migrate()
    with connect() as db:
        db.execute("""UPDATE workers SET provision_state='failed' WHERE provision_state='configuring'""")
    stop = threading.Event()
    threads = [threading.Thread(target=target, args=(stop,), daemon=True)
               for target in (scheduler_loop, broker.loop)]
    for thread in threads:
        thread.start()
    try:
        yield
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=6)
        if app.state.kinescope:
            app.state.kinescope.client.close()


app = FastAPI(title="KFARM", version="1.0", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)
app.mount("/static", StaticFiles(directory=FRONTEND / "assets"), name="static")

app.include_router(accounts.router)
app.include_router(jobs.router)
app.include_router(workers.router)
app.include_router(agents.router)
app.include_router(catalog.router)
app.include_router(status.router)


@app.middleware("http")
async def security(request, call_next):
    configured_origin = getattr(app.state, "public_origin", None)
    https_required = not lab() and not (configured_origin or "").startswith("http://")
    if https_required and request.url.scheme != "https":
        return JSONResponse({"detail": "Требуется HTTPS"}, 400)
    if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") not in {None, configured_origin}:
        return JSONResponse({"detail": "Запрос с чужого origin"}, 403)
    length = request.headers.get("content-length")
    if request.method in {"POST", "PATCH"} and (
        request.headers.get("transfer-encoding") or (length and (not length.isdecimal() or int(length) > 32768))
    ):
        return JSONResponse({"detail": "Запрос слишком велик"}, 413)
    response = await call_next(request)
    response.headers.update({
        "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; frame-src https://kinescope.io; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    })
    if https_required:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


@app.exception_handler(RequestValidationError)
async def validation_error(_request, _error):
    return JSONResponse({"detail": "Проверьте формат и ограничения полей"}, 422)


@app.exception_handler(OperationalError)
async def database_error(_request, _error):
    return JSONResponse({"detail": "Хранилище временно недоступно"}, 503)


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


@app.get("/health")
def health():
    with connect() as db:
        db.execute("SELECT 1")
    return {"ok": True}
