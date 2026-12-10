import csv
import io
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from psycopg import OperationalError
from psycopg.conninfo import conninfo_to_dict
from psycopg.errors import UniqueViolation

from . import broker, provision, scheduler as queue
from .db import Jsonb, audit, connect, event, lock_scheduler, migrate
from .domain import (HEARTBEAT_SECONDS, LEASE_SECONDS, MAX_ID, TRANSITIONS, digest, origin,
                     parse_range, progress, storage_root, token, utcnow)
from .kinescope import Kinescope
from .public_kinescope import PublicKinescope
from .models import (Check, DownloadResult, FileProgress, Heartbeat, Job, JobPatch, Lease, Login,
                     Registration, SourceCheck, WorkerProvision, WorkerSettings)

LOG = logging.getLogger("kfarm")
HASHER = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=2)
DUMMY_PASSWORD = HASHER.hash(token())
BEARER = HTTPBearer(auto_error=False)
STATIC = Path(__file__).parent / "static"


def lab():
    return os.getenv("KFARM_LAB") == "1"


def scheduler_loop(stop):
    while not stop.is_set():
        try:
            with connect() as db:
                queue.tick(db)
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
app.mount("/static", StaticFiles(directory=STATIC), name="static")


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
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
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
    return FileResponse(STATIC / "index.html")


@app.get("/health")
def health():
    with connect() as db:
        db.execute("SELECT 1")
    return {"ok": True}


def find_token(auth):
    if not auth or not re.fullmatch(r"[A-Za-z0-9_-]{43}", auth.credentials):
        raise HTTPException(401, "Требуется токен")
    return digest(auth.credentials)


def user(auth: HTTPAuthorizationCredentials = Depends(BEARER)):
    hashed = find_token(auth)
    with connect() as db:
        account = db.execute("""SELECT u.id,u.username,r.role FROM sessions s JOIN users u ON u.id=s.user_id
         JOIN user_roles r ON r.user_id=u.id WHERE s.token_hash=%s AND s.expires_at>now()""", [hashed]).fetchone()
    if not account:
        raise HTTPException(401, "Сессия истекла")
    return account


def operator(account=Depends(user)):
    if account["role"] not in {"operator", "administrator"}:
        raise HTTPException(403, "Требуется роль оператора")
    return account


def administrator(account=Depends(user)):
    if account["role"] != "administrator":
        raise HTTPException(403, "Требуется роль администратора")
    return account


def principal(worker_id: UUID, auth: HTTPAuthorizationCredentials = Depends(BEARER)):
    with connect() as db:
        record = db.execute("SELECT * FROM workers WHERE id=%s AND token_hash=%s",
                            [worker_id, find_token(auth)]).fetchone()
    if not record:
        raise HTTPException(401, "Требуется токен агента")
    return record


def own_job(db, job_id, who):
    job = db.execute("SELECT * FROM jobs WHERE id=%s AND (owner=%s OR %s)", [job_id, who["id"], who["role"] == "administrator"]).fetchone()
    if not job:
        raise HTTPException(404, "Задание не найдено")
    return job


def own_worker(db, worker_id, who):
    worker = db.execute("SELECT * FROM workers WHERE id=%s AND (owner=%s OR %s)", [worker_id, who["id"], who["role"] == "administrator"]).fetchone()
    if not worker:
        raise HTTPException(404, "ВМ не найдена")
    return worker


def worker_ids(db, ids, account):
    workers = set(ids)
    count = db.execute("SELECT count(*) AS n FROM workers WHERE id=ANY(%s) AND owner=%s",
                       [list(workers), account["id"]]).fetchone()["n"]
    if count != len(workers):
        raise HTTPException(422, "Выберите ВМ из своего парка")
    return workers


def registration_enabled():
    return os.getenv("KFARM_OPEN_REGISTRATION", "1" if lab() else "0") == "1"


@app.get("/api/registration")
def registration_settings():
    return {"enabled": registration_enabled()}


@app.post("/api/registration", status_code=201)
def register_account(data: Registration, request: Request):
    if not registration_enabled():
        raise HTTPException(403, "Самостоятельная регистрация отключена")
    remote = request.client.host if request.client else "unknown"
    with connect() as db:
        allowed = db.execute("""INSERT INTO rate_clock(key,next_at) VALUES (%s,now()+interval '5 seconds')
            ON CONFLICT(key) DO UPDATE SET next_at=EXCLUDED.next_at
            WHERE rate_clock.next_at<=now() RETURNING key""", ["signup:" + digest(remote)]).fetchone()
    if not allowed:
        raise HTTPException(429, "Подождите несколько секунд перед повторной регистрацией")
    uid, name = uuid4(), data.username.lower()
    password_hash = HASHER.hash(data.password)
    with connect() as db:
        row = db.execute("""INSERT INTO users VALUES (%s,%s,%s) ON CONFLICT(username) DO NOTHING RETURNING id""",
                         [uid, name, password_hash]).fetchone()
        if not row:
            raise HTTPException(409, "Логин уже занят")
        db.execute("INSERT INTO user_roles VALUES (%s,'operator')", [uid])
        audit(db, uid, "register")
    return {"username": name}


@app.post("/api/login")
def login(data: Login, request: Request):
    remote = request.client.host if request.client else "unknown"
    key = "login:" + digest(remote)
    name = data.username.strip().lower()
    with connect() as db:
        allowed = db.execute("""INSERT INTO rate_clock(key,next_at) VALUES (%s,now()+interval '1 second')
          ON CONFLICT(key) DO UPDATE SET next_at=EXCLUDED.next_at WHERE rate_clock.next_at<=now() RETURNING key""",
          [key]).fetchone()
        if not allowed:
            raise HTTPException(429, "Подождите секунду перед повторным входом")
        account = db.execute("""SELECT u.*,r.role FROM users u JOIN user_roles r ON r.user_id=u.id
                                WHERE u.username=%s""", [name]).fetchone()
    try:
        HASHER.verify(account["password_hash"] if account else DUMMY_PASSWORD, data.password)
    except VerifyMismatchError:
        account = None
    if not account:
        raise HTTPException(401, "Неверный логин или пароль")
    bearer = token()
    with connect() as db:
        db.execute("DELETE FROM sessions WHERE expires_at<now()")
        db.execute("INSERT INTO sessions VALUES (%s,%s,now()+interval '8 hours')",
                   [digest(bearer), account["id"]])
        audit(db, account["id"], "login")
    return {"token": bearer, "username": account["username"], "role": account["role"]}


@app.get("/api/me")
def me(account=Depends(user)):
    return account


@app.post("/api/logout")
def logout(account=Depends(user), auth=Depends(BEARER)):
    with connect() as db:
        db.execute("DELETE FROM sessions WHERE token_hash=%s", [find_token(auth)])
        audit(db, account["id"], "logout")
    return {"ok": True}


@app.post("/api/jobs", status_code=201)
def create_job(data: Job, request: Request, account=Depends(operator)):
    try:
        low, high = parse_range(data.range)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    if not data.name.strip():
        raise HTTPException(422, "Укажите название задания")
    if data.max_ids:
        cap = min(MAX_ID, low + data.max_ids - 1)
        high = cap if high is None else min(cap, high)
    jid = uuid4()
    source = request.app.state.kinescope
    mode = "kinescope" if source and source.owner == account["username"] else "catalog"
    with connect() as db:
        workers = worker_ids(db, data.worker_ids, account)
        db.execute("""INSERT INTO jobs(id,owner,name,range_start,range_end,cursor_id,missing_cursor,
             block_size,threads,timeout,retries,scan_rps,download_rps,max_downloads,stop_missing,max_seconds,source,mode)
             VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
             [jid, account["id"], data.name.strip(), low, high, low, low, data.block_size, data.threads,
              data.timeout, data.retries, data.scan_rps, data.download_rps, data.max_downloads,
              data.stop_missing, data.max_seconds, mode, data.mode])
        for wid in workers:
            db.execute("INSERT INTO job_workers VALUES (%s,%s)", [jid, wid])
        audit(db, account["id"], "create", job=jid)
        event(db, "create", "created", jid)
    return {"id": jid}


def job_view(db, job):
    jid = job["id"]
    stats = db.execute("""SELECT count(*) FILTER(WHERE check_status IS NOT NULL) AS checked,
       count(*) FILTER(WHERE checked_at>now()-interval '10 seconds')/10.0 AS rate,
       count(*) FILTER(WHERE check_status='found') AS found, count(*) FILTER(WHERE status='completed') AS done,
       count(*) FILTER(WHERE status='failed') AS errors, count(*) FILTER(WHERE status='downloading') AS downloading,
       count(*) FILTER(WHERE status IN ('download_queued','retry_wait','rate_limited')) AS waiting,
       coalesce(sum(retry_count),0) AS retries FROM items WHERE job_id=%s""", [jid]).fetchone()
    volume = db.execute("""SELECT coalesce(sum(bytes),0) AS bytes,
      coalesce(sum(bytes) FILTER(WHERE downloaded_at>now()-interval '10 seconds'),0)/10.0 AS bytes_rate
      FROM files f JOIN downloads d ON d.id=f.download_id WHERE d.job_id=%s""", [jid]).fetchone()
    stats.update(volume)
    capacity = db.execute("""SELECT count(*) FILTER(WHERE state='leased') AS active_threads,
        count(DISTINCT worker_id) FILTER(WHERE state='leased') AS active_workers,
        count(*) FILTER(WHERE state IN ('ready','publishing')) AS queue_size,
        extract(epoch FROM now()-min(created_at) FILTER(WHERE state IN ('ready','publishing'))) AS oldest_seconds
        FROM tickets WHERE job_id=%s""", [jid]).fetchone()
    stats.update(capacity)
    stats["worker_ids"] = [row["worker_id"] for row in db.execute(
        "SELECT worker_id FROM job_workers WHERE job_id=%s", [jid])]
    elapsed = max(1, ((job["ended_at"] or utcnow()) - job["started_at"]).total_seconds()) if job["started_at"] else 1
    stats["average_rate"] = round(stats["checked"] / elapsed, 2)
    stats["average_bytes_rate"] = round(float(stats["bytes"]) / elapsed, 2)
    total = job["range_end"] - job["range_start"] + 1 if job["range_end"] is not None else None
    checked = db.execute("""SELECT count(*) AS requests,
      count(*) FILTER(WHERE http_status=429) AS limited,
      avg(duration_ms) FILTER(WHERE stage='scan') AS scan_ms,
      avg(duration_ms) FILTER(WHERE stage='download') AS download_ms
      FROM request_metrics WHERE job_id=%s AND recorded_at>now()-interval '10 minutes'""", [jid]).fetchone()
    stats.update(checked)
    stats["http_statuses"] = {str(row["http_status"]): row["n"] for row in db.execute("""
      SELECT http_status,count(*) AS n FROM request_metrics WHERE job_id=%s AND http_status IS NOT NULL
      AND recorded_at>now()-interval '10 minutes' GROUP BY http_status""", [jid])}
    alerts = []
    if job["state"] == "running":
        if utcnow() - (job["last_progress"] or job["started_at"]) > timedelta(seconds=30):
            alerts.append("Задание не продвигается более 30 секунд")
        elif elapsed > 40 and stats["average_rate"] > 0.1 and float(stats["rate"]) < stats["average_rate"] / 2 and not job["load_penalty"]:
            alerts.append("Снизилась скорость проверки")
        if checked["limited"] >= 3:
            alerts.append("За 10 минут получено несколько ответов HTTP 429")
    view = {**job, **stats, **progress(total, stats["checked"], float(stats["rate"])), "total": total, "alerts": alerts}
    for key in ("range_start", "range_end", "cursor_id", "missing_cursor"):
        if view[key] is not None:
            view[key] = str(view[key])
    return view


@app.get("/api/jobs")
def jobs(account=Depends(user), offset: int = 0):
    with connect() as db:
        rows = db.execute("SELECT * FROM jobs WHERE (owner=%s OR %s) ORDER BY created_at DESC LIMIT 50 OFFSET %s",
                          [account["id"], account["role"] == "administrator", max(0, offset)]).fetchall()
        return [job_view(db, job) for job in rows]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: UUID, account=Depends(user)):
    with connect() as db:
        return job_view(db, own_job(db, job_id, account))


def update_allowed(db, table, identity, changes):
    from psycopg import sql

    if changes:
        assignments = sql.SQL(",").join(sql.SQL("{}=%s").format(sql.Identifier(key)) for key in changes)
        db.execute(sql.SQL("UPDATE {} SET {} WHERE id=%s").format(sql.Identifier(table), assignments),
                   [*changes.values(), identity])


@app.patch("/api/jobs/{job_id}")
def patch_job(job_id: UUID, data: JobPatch, account=Depends(operator)):
    with connect() as db:
        lock_scheduler(db)
        own_job(db, job_id, account)
        changes = data.model_dump(exclude_none=True)
        if members := changes.pop("worker_ids", None):
            members = list(worker_ids(db, members, account))
            db.execute("DELETE FROM job_workers WHERE job_id=%s AND NOT (worker_id=ANY(%s))", [job_id, members])
            for member in members:
                db.execute("INSERT INTO job_workers VALUES (%s,%s) ON CONFLICT DO NOTHING", [job_id, member])
        update_allowed(db, "jobs", job_id, changes)
        audit(db, account["id"], "update_job", job=job_id)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/retry-errors")
def retry_errors(job_id: UUID, account=Depends(operator)):
    with connect() as db:
        lock_scheduler(db)
        job = own_job(db, job_id, account)
        if job["state"] not in {"running", "completed"}:
            raise HTTPException(409, "Повтор доступен для активного или завершённого задания")
        tickets = db.execute("""SELECT t.* FROM tickets t JOIN downloads d ON d.id=t.id
          JOIN items i ON i.job_id=d.job_id AND i.external_id=d.external_id
          WHERE t.job_id=%s AND t.state='done' AND i.status='failed' LIMIT 1000""", [job_id]).fetchall()
        for ticket in tickets:
            db.execute("UPDATE tickets SET retries=0 WHERE id=%s", [ticket["id"]])
            queue.requeue(db, ticket, excluded={}, priority=0)
            queue.update_item(db, job_id, ticket["payload"]["video_id"], "download_queued")
        failures = db.execute("""SELECT i.external_id FROM items i WHERE i.job_id=%s AND i.status='failed'
                                 AND i.check_status='failed' LIMIT 1000""", [job_id]).fetchall()
        for failure in failures:
            video = failure["external_id"]
            cid = uuid4()
            db.execute("""INSERT INTO range_chunks(id,job_id,range_start,range_end,next_id,recheck)
                          VALUES (%s,%s,%s,%s,%s,true)""", [cid, job_id, video, video, video])
            queue.add_ticket(db, cid, job_id, "scan", {"range_start": video, "range_end": video})
            db.execute("UPDATE items SET status='pending',check_status=NULL WHERE job_id=%s AND external_id=%s",
                       [job_id, video])
        count = len(tickets) + len(failures)
        if count:
            db.execute("UPDATE jobs SET state='running',ended_at=NULL WHERE id=%s", [job_id])
        audit(db, account["id"], "retry_errors", job=job_id)
    return {"count": count}


@app.post("/api/jobs/{job_id}/{action}")
def transition(job_id: UUID, action: str, account=Depends(operator)):
    with connect() as db:
        lock_scheduler(db)
        job = own_job(db, job_id, account)
        target = TRANSITIONS.get(action, {}).get(job["state"])
        if not target:
            raise HTTPException(409, "Переход между состояниями недоступен")
        if action == "stop":
            queue.stop(db, job_id, "manual")
        else:
            db.execute("UPDATE jobs SET state=%s,started_at=coalesce(started_at,now()) WHERE id=%s", [target, job_id])
        audit(db, account["id"], action, job=job_id)
        event(db, action, target, job_id)
    return {"state": target}


def item_rows(db, job_id, status, after, limit):
    return db.execute("""SELECT i.external_id,i.status,i.http_status,i.updated_at,m.data,m.discovered_at,
        f.bytes,f.sha256,f.storage_path,f.mime,f.downloaded_at,w.name AS worker
        FROM items i LEFT JOIN media_metadata m USING(job_id,external_id)
        LEFT JOIN downloads d USING(job_id,external_id) LEFT JOIN files f ON f.download_id=d.id
        LEFT JOIN workers w ON w.id=f.worker_id
        WHERE i.job_id=%s AND i.external_id>%s AND (%s='' OR i.status=%s)
        ORDER BY i.external_id LIMIT %s""", [job_id, after, status, status, limit]).fetchall()


@app.get("/api/jobs/{job_id}/items")
def items(job_id: UUID, status: str = "", after: int = -1, account=Depends(user)):
    with connect() as db:
        own_job(db, job_id, account)
        rows = item_rows(db, job_id, status, max(-1, min(after, MAX_ID)), 100)
    return [{**row, "external_id": str(row["external_id"])} for row in rows]


@app.get("/api/jobs/{job_id}/export")
def export(job_id: UUID, status: str = "", after: int = -1, account=Depends(user)):
    with connect() as db:
        own_job(db, job_id, account)
        rows = item_rows(db, job_id, status, max(-1, min(after, MAX_ID)), 10000)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["id", "status", "title", "bytes", "sha256", "worker"])

    def cell(value):
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    for row in rows:
        writer.writerow([row["external_id"], row["status"], cell((row["data"] or {}).get("title", "")),
                         row["bytes"], row["sha256"], cell(row["worker"])])
    return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=results.csv"})


@app.get("/api/jobs/{job_id}/events")
def events(job_id: UUID, worker_id: UUID | None = None, external_id: int | None = None, status: str = "",
           since: str = "", until: str = "", account=Depends(user)):
    from datetime import datetime

    try:
        dates = [datetime.fromisoformat(value) if value else None for value in (since, until)]
        if any(value and value.tzinfo is None for value in dates):
            raise ValueError
    except ValueError as error:
        raise HTTPException(422, "Укажите время ISO 8601 с часовым поясом") from error
    with connect() as db:
        own_job(db, job_id, account)
        rows = db.execute("""SELECT * FROM events WHERE job_id=%s AND (%s::uuid IS NULL OR worker_id=%s)
         AND (%s::bigint IS NULL OR external_id=%s) AND (%s='' OR result=%s)
         AND (%s::timestamptz IS NULL OR time>=%s) AND (%s::timestamptz IS NULL OR time<=%s)
         ORDER BY time DESC,id DESC LIMIT 250""",
         [job_id, worker_id, worker_id, external_id, external_id, status, status, dates[0], dates[0],
          dates[1], dates[1]]).fetchall()
    return [{**row, "external_id": str(row["external_id"]) if row["external_id"] is not None else None} for row in rows]


@app.get("/api/audit")
def audit_history(account=Depends(user)):
    with connect() as db:
        return db.execute("SELECT * FROM audit_log WHERE user_id=%s ORDER BY id DESC LIMIT 200",
                          [account["id"]]).fetchall()


def worker_view(db, worker):
    wid = worker["id"]
    metrics = worker["metrics"]
    alerts = []
    online = worker["heartbeat"] and utcnow() - worker["heartbeat"] < timedelta(seconds=2 * HEARTBEAT_SECONDS)
    if not online:
        alerts.append("Нет heartbeat")
    if worker["version"] and worker["version"] not in {"1", "2", "3"}:
        alerts.append("Версия агента несовместима")
    if metrics and metrics["disk_free"] <= worker["min_disk_bytes"]:
        alerts.append("Мало места на диске")
    if metrics and (metrics["ram_free"] < worker["min_ram_bytes"] or metrics["ram_percent"] >= 90):
        alerts.append("Высокая загрузка RAM")
    if metrics and metrics["cpu"] >= 90:
        alerts.append("Высокая загрузка CPU")
    active = db.execute("""SELECT t.id,t.job_id,t.kind,t.payload,t.leased_at,c.next_id,c.range_end,
       a.downloaded_bytes FROM tickets t LEFT JOIN range_chunks c ON c.id=t.id
       LEFT JOIN download_attempts a ON a.download_id=t.id AND a.epoch=t.epoch
       WHERE t.worker_id=%s AND t.state='leased'""", [wid]).fetchall()
    errors = db.execute("""SELECT count(*) AS n FROM events WHERE worker_id=%s AND code IS NOT NULL
                           AND time>now()-interval '10 minutes'""", [wid]).fetchone()["n"]
    if errors >= 5:
        alerts.append("Рост числа ошибок")
    fields = ("id", "name", "host", "ssh_port", "ssh_user", "threads", "storage_path", "enabled", "request_rps",
              "min_disk_bytes", "min_ram_bytes", "provision_state", "heartbeat", "metrics", "version")
    safe = {key: worker[key] for key in fields}
    safe["host"] = str(safe["host"]) if safe["host"] else None
    for work in active:
        if work["kind"] == "scan":
            work["next_id"], work["range_end"] = str(work["next_id"]), str(work["range_end"])
        else:
            work["payload"]["video_id"] = str(work["payload"]["video_id"])
    return {**safe, "online": bool(online), "healthy": queue.healthy(worker), "alerts": alerts,
            "active": active, "errors": errors}


@app.get("/api/users")
def accounts(account=Depends(administrator)):
    with connect() as db:
        return db.execute("""SELECT u.id, u.username, r.role FROM users u
                             JOIN user_roles r ON r.user_id=u.id ORDER BY u.username""").fetchall()


def collection_owner(owner_id, account):
    if account["role"] == "administrator":
        return owner_id
    if owner_id is not None and owner_id != account["id"]:
        raise HTTPException(403, "Доступен только ваш кабинет")
    return account["id"]


@app.get("/api/workers")
def workers(owner_id: UUID | None = None, account=Depends(user)):
    owner = collection_owner(owner_id, account)
    with connect() as db:
        records = db.execute("""SELECT * FROM workers WHERE (%s::uuid IS NULL OR owner=%s)
                                ORDER BY name, id""", [owner, owner]).fetchall()
        return [{**worker_view(db, worker), "owned": worker["owner"] == account["id"]} for worker in records]


@app.get("/api/workers/{worker_id}")
def get_worker(worker_id: UUID, account=Depends(user)):
    with connect() as db:
        return worker_view(db, own_worker(db, worker_id, account))


@app.get("/api/workers/{worker_id}/metrics")
def worker_metrics(worker_id: UUID, account=Depends(user)):
    with connect() as db:
        own_worker(db, worker_id, account)
        return db.execute("""SELECT recorded_at,data FROM worker_metrics
                             WHERE worker_id=%s ORDER BY recorded_at DESC LIMIT 300""", [worker_id]).fetchall()


@app.get("/api/workers/{worker_id}/events")
def worker_events(worker_id: UUID, account=Depends(user)):
    with connect() as db:
        own_worker(db, worker_id, account)
        return db.execute("SELECT * FROM events WHERE worker_id=%s ORDER BY id DESC LIMIT 200", [worker_id]).fetchall()


@app.patch("/api/workers/{worker_id}")
def patch_worker(worker_id: UUID, data: WorkerSettings, account=Depends(operator)):
    with connect() as db:
        lock_scheduler(db)
        own_worker(db, worker_id, account)
        update_allowed(db, "workers", worker_id, data.model_dump(exclude_unset=True))
        audit(db, account["id"], "update_worker", worker=worker_id)
    return {"ok": True}


def require_available_ssh_target(db, host, port, worker_id):
    existing = db.execute("""SELECT 1 FROM workers WHERE host=%s AND ssh_port=%s AND id<>%s
                             AND provision_state IN ('configuring', 'configured') LIMIT 1""",
                          [host, port, worker_id]).fetchone()
    if existing:
        raise HTTPException(409, "Этот SSH-адрес уже используется")
    allowed = db.execute("""INSERT INTO rate_clock(key,next_at) VALUES (%s,now()+interval '30 seconds')
                            ON CONFLICT(key) DO UPDATE SET next_at=EXCLUDED.next_at
                            WHERE rate_clock.next_at<=now() RETURNING key""",
                         ["provision:" + digest(f"{host}:{port}")]).fetchone()
    if not allowed:
        raise HTTPException(429, "Подождите 30 секунд перед повторным подключением")


@app.post("/api/workers", status_code=202)
def add_worker(data: WorkerProvision, tasks: BackgroundTasks, account=Depends(operator)):
    if not data.name.strip():
        raise HTTPException(422, "Укажите имя ВМ")
    try:
        host = provision.validate(data)
        data.storage_path = storage_root(data.storage_path)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    wid, agent_token = uuid4(), token()
    try:
        with connect() as db:
            lock_scheduler(db)
            require_available_ssh_target(db, host, data.ssh_port, wid)
            db.execute("""INSERT INTO workers(id,owner,name,host,ssh_port,ssh_user,host_key,storage_path,
               min_disk_bytes,min_ram_bytes,threads,request_rps,token_hash,provision_state)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'configuring')""",
               [wid, account["id"], data.name.strip(), host, data.ssh_port, data.ssh_user, data.host_key,
                data.storage_path, data.min_free_space_gb * 1024**3, data.min_ram_mb * 1024**2,
                data.threads, data.request_rps, digest(agent_token)])
            audit(db, account["id"], "provision", worker=wid)
    except UniqueViolation as error:
        raise HTTPException(409, "Имя ВМ уже используется") from error
    tasks.add_task(provision.provision, wid, data, host, agent_token)
    return {"id": wid}


@app.post("/api/workers/{worker_id}/provision", status_code=202)
def reprovision(worker_id: UUID, data: WorkerProvision, tasks: BackgroundTasks, account=Depends(operator)):
    try:
        host = provision.validate(data)
        data.storage_path = storage_root(data.storage_path)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    agent_token = token()
    with connect() as db:
        lock_scheduler(db)
        worker = own_worker(db, worker_id, account)
        if worker["provision_state"] == "configuring":
            raise HTTPException(409, "Конфигурация уже выполняется")
        if data.storage_path != worker["storage_path"]:
            raise HTTPException(409, "Каталог привязан к ВМ")
        if account["role"] != "administrator" and (host != str(worker["host"]) or data.ssh_port != worker["ssh_port"]):
            raise HTTPException(409, "IP и SSH-порт привязаны к ВМ")
        require_available_ssh_target(db, host, data.ssh_port, worker_id)
        db.execute("""UPDATE workers SET host=%s,ssh_port=%s,ssh_user=%s,host_key=%s,token_hash=%s,
                      heartbeat=NULL,provision_state='configuring',threads=%s,request_rps=%s,
                      min_disk_bytes=%s,min_ram_bytes=%s WHERE id=%s""",
                   [host, data.ssh_port, data.ssh_user, data.host_key, digest(agent_token),
                    data.threads, data.request_rps, data.min_free_space_gb * 1024**3,
                    data.min_ram_mb * 1024**2, worker_id])
        audit(db, account["id"], "reprovision_rotate_token", worker=worker_id)
    tasks.add_task(provision.provision, worker_id, data, host, agent_token)
    return {"id": worker_id}


def beat(db, worker, data):
    wid, metrics = worker["id"], Jsonb(data.model_dump(exclude={"version"}))
    modified = db.execute("""UPDATE workers SET heartbeat=clock_timestamp(),version=%s,metrics=%s
                            WHERE id=%s AND token_hash=%s RETURNING id""",
                         [data.version, metrics, wid, worker["token_hash"]]).fetchone()
    if not modified:
        raise HTTPException(401, "Токен был заменён")
    db.execute("INSERT INTO worker_metrics(worker_id,data) VALUES (%s,%s)", [wid, metrics])
    db.execute("DELETE FROM worker_metrics WHERE worker_id=%s AND recorded_at<now()-interval '24 hours'", [wid])


@app.post("/api/workers/register")
def register(worker_id: UUID, data: Heartbeat, worker=Depends(principal)):
    with connect() as db:
        beat(db, worker, data)
        event(db, "register", "online", worker=worker_id, component="agent")
    return agent_config(worker)


def agent_config(worker):
    return {"heartbeat": HEARTBEAT_SECONDS, "lease_seconds": LEASE_SECONDS,
            "min_disk": worker["min_disk_bytes"], "min_ram": worker["min_ram_bytes"]}


@app.post("/api/workers/{worker_id}/heartbeat")
def heartbeat(worker_id: UUID, data: Heartbeat, worker=Depends(principal)):
    with connect() as db:
        lock_scheduler(db)
        beat(db, worker, data)
        leases = db.execute("""UPDATE tickets t SET lease_expires_at=clock_timestamp()+make_interval(secs=>%s)
          FROM jobs j,job_workers jw WHERE t.job_id=j.id AND jw.job_id=j.id AND jw.worker_id=%s
          AND t.worker_id=%s AND t.state='leased' AND t.lease_expires_at>clock_timestamp()
          AND j.state IN ('running','pausing') AND EXISTS
          (SELECT 1 FROM workers w WHERE w.id=t.worker_id AND w.enabled)
          RETURNING t.id,t.epoch""", [LEASE_SECONDS, worker_id, worker_id]).fetchall()
    return {**agent_config(worker), "active": [{"ticket_id": row["id"], "epoch": row["epoch"]} for row in leases]}


@app.post("/api/workers/{worker_id}/lease")
def lease(worker_id: UUID, worker=Depends(principal)):
    with connect() as db:
        work = queue.claim(db, worker)
    return work if work else Response(status_code=204)


def active(db, worker, data, kind=None):
    lock_scheduler(db)
    if not db.execute("SELECT 1 FROM workers WHERE id=%s AND token_hash=%s",
                      [worker["id"], worker["token_hash"]]).fetchone():
        raise HTTPException(401, "Токен был заменён")
    record = queue.lease_record(db, worker["id"], data.ticket_id, data.epoch)
    if record and (kind is None or record["kind"] == kind):
        return record
    done = db.execute("""SELECT kind FROM tickets WHERE id=%s AND worker_id=%s AND epoch=%s AND state='done'""",
                      [data.ticket_id, worker["id"], data.epoch]).fetchone()
    if done and (kind is None or done["kind"] == kind):
        return None
    raise HTTPException(409, "Аренда завершена")


@app.post("/api/workers/{worker_id}/progress")
def completion_check(worker_id: UUID, data: Check, request: Request, worker=Depends(principal)):
    if data.metadata:
        if data.metadata.provider_video_id or data.metadata.provider_asset_id or data.metadata.provider_md5:
            raise HTTPException(422, "Метаданные Kinescope получает координатор")
        source = request.app.state.catalog_origin
        data.metadata.source_url = f"{source}/catalog/{data.external_id}"
        data.metadata.download_url = f"{source}/media/{data.external_id}" if data.metadata.download_allowed else None
    with connect() as db:
        record = active(db, worker, data, "scan")
        if record and record["source"] != "catalog":
            raise HTTPException(409, "Ожидается результат API Kinescope")
        state = queue.scan_progress(db, record, data) if record else "duplicate"
        if state == "conflict":
            raise HTTPException(409, "Устаревшая контрольная точка блока")
    return {"state": state}


def download_result(worker, data):
    with connect() as db:
        record = active(db, worker, data, "download")
        state = queue.release_download(db, record, data) if record else "duplicate"
        if state == "conflict":
            raise HTTPException(409, "Размер или контрольная сумма не совпадают")
    return {"state": state}


@app.post("/api/workers/{worker_id}/complete")
def complete(worker_id: UUID, data: DownloadResult, worker=Depends(principal)):
    if data.status != "completed":
        raise HTTPException(422, "Ожидается завершённая загрузка")
    return download_result(worker, data)


@app.post("/api/workers/{worker_id}/fail")
def fail(worker_id: UUID, data: DownloadResult, worker=Depends(principal)):
    if data.status == "completed":
        raise HTTPException(422, "Ожидается ошибка загрузки")
    return download_result(worker, data)


@app.post("/api/workers/{worker_id}/file-progress")
def file_progress(worker_id: UUID, data: FileProgress, worker=Depends(principal)):
    with connect() as db:
        record = active(db, worker, data, "download")
        if record:
            db.execute("""UPDATE download_attempts SET downloaded_bytes=%s,phase=coalesce(%s,phase) WHERE download_id=%s AND epoch=%s""",
                       [min(data.bytes, record["payload"]["metadata"].get("bytes") or data.bytes), data.phase, data.ticket_id, data.epoch])
    return {"ok": True}


@app.post("/api/workers/{worker_id}/permit")
def permit(worker_id: UUID, data: Lease, worker=Depends(principal)):
    return request_permit(worker_id, data, worker)


def request_permit(worker_id, data, worker):
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(790381)")
        ticket = queue.lease_record(db, worker_id, data.ticket_id, data.epoch)
        if not ticket or not worker["enabled"]:
            raise HTTPException(409, "Аренда завершена")
        job = db.execute("SELECT * FROM jobs WHERE id=%s", [ticket["job_id"]]).fetchone()
        stage = "scan" if ticket["kind"] == "scan" else "download"
        current = utcnow()
        if job["backoff_until"] and job["backoff_until"] > current:
            return {"wait": (job["backoff_until"] - current).total_seconds()}
        rates = {
            "site": int(os.getenv("GLOBAL_RPS", "25")),
            f"worker:{worker_id}": worker["request_rps"],
            f"job:{job['id']}:{stage}": max(1, job[f"{stage}_rps"] // 2**job["load_penalty"]),
        }
        next_allowed = db.execute("SELECT max(next_at) AS time FROM rate_clock WHERE key=ANY(%s)",
                                  [list(rates) + ["site_backoff"]]).fetchone()["time"]
        if next_allowed and next_allowed > current:
            return {"wait": (next_allowed - current).total_seconds()}
        for key, rate in rates.items():
            db.execute("""INSERT INTO rate_clock(key,next_at) VALUES (%s,%s)
               ON CONFLICT(key) DO UPDATE SET next_at=EXCLUDED.next_at""", [key, current + timedelta(seconds=1/rate)])
    return {"wait": 0}


def kinescope_context(db, request, worker, data, kind):
    record = active(db, worker, data, kind)
    if record is None:
        return None, None
    provider = request.app.state.kinescope
    account = db.execute("""SELECT u.username FROM jobs j JOIN users u ON u.id=j.owner WHERE j.id=%s""",
                         [record["job_id"]]).fetchone()
    if record["source"] != "kinescope" or provider is None or account["username"] != provider.owner:
        raise HTTPException(409, "Источник Kinescope недоступен для этой аренды")
    return provider, record


@app.post("/api/workers/{worker_id}/kinescope/check")
def kinescope_check(worker_id: UUID, data: SourceCheck, request: Request, worker=Depends(principal)):
    with connect() as db:
        provider, record = kinescope_context(db, request, worker, data, "scan")
        if not record:
            return {"state": "done"}
        chunk = db.execute("SELECT next_id FROM range_chunks WHERE id=%s", [record["id"]]).fetchone()
        if data.external_id < chunk["next_id"] and data.external_id >= record["payload"]["range_start"]:
            return {"state": "duplicate"}
        if data.external_id != chunk["next_id"]:
            raise HTTPException(409, "Устаревшая контрольная точка блока")
    if provider.contains(data.external_id):
        permit_result = request_permit(worker_id, data, worker)
        if permit_result["wait"]:
            return permit_result
    start = time.monotonic()
    report, _ = provider.inspect(data.external_id, record["timeout"])
    checked = Check(**data.model_dump(), **report, duration_ms=min(1200000, round((time.monotonic() - start) * 1000)))
    with connect() as db:
        current = active(db, worker, data, "scan")
        state = queue.scan_progress(db, current, checked) if current else "done"
        if state == "conflict":
            raise HTTPException(409, "Устаревшая контрольная точка блока")
    return {"state": state}


@app.post("/api/workers/{worker_id}/kinescope/link")
def kinescope_link(worker_id: UUID, data: Lease, request: Request, worker=Depends(principal)):
    with connect() as db:
        provider, record = kinescope_context(db, request, worker, data, "download")
        if not record:
            return {"status": "failed"}
    permit_result = request_permit(worker_id, data, worker)
    if permit_result["wait"]:
        return permit_result
    report, link = provider.inspect(record["payload"]["video_id"], record["timeout"])
    status = report["status"]
    if status != "found":
        return {"status": status if status != "not_found" else "failed",
                "retry_after": report.get("retry_after", 0), "http_status": report.get("http_status")}
    current = report["metadata"]
    snapshot = record["payload"]["metadata"]
    if not link:
        return {"status": "skipped"}
    fields = ("provider_video_id", "provider_asset_id", "provider_md5", "bytes", "mime")
    if any(current.get(key) != snapshot.get(key) for key in fields) or (
        current.get("delivery", "file") != snapshot.get("delivery", "file")
    ):
        return {"status": "integrity"}
    with connect() as db:
        if not active(db, worker, data, "download"):
            return {"status": "failed"}
    return {"status": "authorized", "url": link}


@app.get("/api/videos")
def videos(offset: int = 0, owner_id: UUID | None = None, account=Depends(user)):
    owner = collection_owner(owner_id, account)
    with connect() as db:
        rows = db.execute("""
            WITH ranked AS (
                SELECT j.id AS job_id,m.external_id,j.state,i.status,m.data,f.bytes,
                       w.name AS host, a.downloaded_bytes AS staged_bytes, a.phase, live.name AS active_host,
                       m.discovered_at,
                       row_number() OVER (PARTITION BY j.owner,j.source,m.external_id ORDER BY
                           CASE i.status WHEN 'completed' THEN 0 WHEN 'downloading' THEN 1
                             WHEN 'download_queued' THEN 2 WHEN 'retry_wait' THEN 3
                             WHEN 'rate_limited' THEN 3 WHEN 'found' THEN 4 WHEN 'cancelled' THEN 4 ELSE 5 END,
                           i.updated_at DESC,m.job_id) AS rank
                FROM media_metadata m JOIN jobs j ON j.id=m.job_id
                JOIN items i ON i.job_id=m.job_id AND i.external_id=m.external_id
                LEFT JOIN downloads d ON d.job_id=m.job_id AND d.external_id=m.external_id
                LEFT JOIN files f ON f.download_id=d.id LEFT JOIN workers w ON f.worker_id=w.id
                LEFT JOIN tickets t ON t.id=d.id AND t.state='leased'
                LEFT JOIN download_attempts a ON a.download_id=d.id AND a.epoch=t.epoch
                LEFT JOIN workers live ON live.id=t.worker_id
                WHERE (%s::uuid IS NULL OR j.owner=%s) AND NOT EXISTS (
                    SELECT 1 FROM hidden_videos h WHERE h.owner=j.owner AND h.source=j.source
                       AND h.external_id=m.external_id)
            )
            SELECT * FROM ranked WHERE rank=1
            ORDER BY discovered_at DESC,job_id,external_id LIMIT 100 OFFSET %s
        """, [owner, owner, max(0, offset)]).fetchall()
    return [{**row, "external_id": str(row["external_id"])} for row in rows]


@app.post("/api/jobs/{job_id}/videos/{video}/download")
def enqueue_video(job_id: UUID, video: int, account=Depends(operator)):
    if not 0 <= video <= MAX_ID:
        raise HTTPException(422, "Некорректный ID видео")
    with connect() as db:
        lock_scheduler(db)
        job = own_job(db, job_id, account)
        if job["state"] not in {"completed", "running"}:
            raise HTTPException(409, "Сначала запустите или завершите проверку")
        found = db.execute("SELECT data FROM media_metadata WHERE job_id=%s AND external_id=%s",
                           [job_id, video]).fetchone()
        if not found or not found["data"].get("download_allowed"):
            raise HTTPException(404, "Разрешённый файл не найден")
        did = uuid4()
        inserted = db.execute("""INSERT INTO downloads VALUES (%s,%s,%s)
                     ON CONFLICT (job_id,external_id) DO NOTHING RETURNING id""", [did, job_id, video]).fetchone()
        queued = bool(inserted)
        if inserted:
            queue.add_ticket(db, did, job_id, "download", {"video_id": video, "metadata": found["data"]})
        else:
            ticket = db.execute("""SELECT t.* FROM downloads d JOIN tickets t ON d.id=t.id
                                 WHERE d.job_id=%s AND d.external_id=%s""", [job_id, video]).fetchone()
            if ticket and ticket["state"] == "cancelled":
                db.execute("UPDATE tickets SET retries=0 WHERE id=%s", [ticket["id"]])
                queue.requeue(db, ticket, excluded={}, priority=0)
                queued = True
        if queued:
            queue.update_item(db, job_id, video, "download_queued")
            db.execute("UPDATE jobs SET state='running',ended_at=NULL WHERE id=%s", [job_id])
    return {"queued": queued}


@app.post("/api/jobs/{job_id}/videos/{video}/cancel")
def cancel_video(job_id: UUID, video: int, account=Depends(operator)):
    if not 0 <= video <= MAX_ID:
        raise HTTPException(422, "Некорректный ID видео")
    with connect() as db:
        lock_scheduler(db)
        own_job(db, job_id, account)
        ticket = db.execute("""SELECT t.* FROM downloads d JOIN tickets t ON d.id=t.id
                              WHERE d.job_id=%s AND d.external_id=%s""", [job_id, video]).fetchone()
        if not ticket:
            raise HTTPException(404, "Загрузка не найдена")
        if ticket["state"] == "cancelled":
            return {"cancelled": True}
        if ticket["state"] not in {"publishing", "ready", "leased"}:
            raise HTTPException(409, "Загрузка уже завершена")
        db.execute("""UPDATE tickets SET state='cancelled',lease_expires_at=NULL WHERE id=%s""", [ticket["id"]])
        db.execute("""UPDATE download_attempts SET ended_at=now(),outcome='cancelled'
                      WHERE download_id=%s AND epoch=%s AND ended_at IS NULL""", [ticket["id"], ticket["epoch"]])
        queue.update_item(db, job_id, video, "cancelled")
        event(db, "cancel_download", "cancelled", job=job_id, worker=ticket["worker_id"], external_id=video)
        audit(db, account["id"], "cancel_download", job=job_id)
    return {"cancelled": True}


@app.delete("/api/jobs/{job_id}/videos/{video}")
def hide_video(job_id: UUID, video: int, account=Depends(operator)):
    if not 0 <= video <= MAX_ID:
        raise HTTPException(422, "Некорректный ID видео")
    with connect() as db:
        lock_scheduler(db)
        job = own_job(db, job_id, account)
        if not db.execute("SELECT 1 FROM media_metadata WHERE job_id=%s AND external_id=%s",
                          [job_id, video]).fetchone():
            raise HTTPException(404, "Видео не найдено")
        active_download = db.execute("""
            SELECT 1 FROM jobs j JOIN downloads d ON d.job_id=j.id JOIN tickets t ON t.id=d.id
            WHERE j.owner=%s AND j.source=%s AND d.external_id=%s
              AND t.state IN ('publishing','ready','leased')
        """, [job["owner"], job["source"], video]).fetchone()
        if active_download:
            raise HTTPException(409, "Сначала отмените загрузку")
        db.execute("""INSERT INTO hidden_videos(owner,source,external_id) VALUES (%s,%s,%s)
                      ON CONFLICT DO NOTHING""", [job["owner"], job["source"], video])
        audit(db, account["id"], "hide_video", job=job_id)
    return {"deleted_from_catalog": True}


@app.get("/api/workers/{worker_id}/health")
def worker_health(worker_id: UUID, account=Depends(user)):
    with connect() as db:
        view = worker_view(db, own_worker(db, worker_id, account))
    heartbeat = view["heartbeat"]
    return {"online": view["online"], "ready": view["enabled"] and view["healthy"],
            "heartbeat": heartbeat, "heartbeat_age_seconds": max(0, (utcnow()-heartbeat).total_seconds()) if heartbeat else None,
            "alerts": view["alerts"]}
