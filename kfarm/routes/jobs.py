"""Job lifecycle, results and event history."""

import csv
import io
from datetime import timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from .. import scheduler
from ..auth import operator, own_job, user, worker_ids
from ..config import lab
from ..db import audit, connect, event, lock_scheduler, update_fields
from ..domain import MAX_ID, TRANSITIONS, parse_range, progress, utcnow
from ..models import Job, JobPatch


router = APIRouter()


@router.post("/api/jobs", status_code=201)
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
    if source and source.allows_account(account["username"]):
        source_kind = "kinescope"
    elif lab():
        source_kind = "catalog"
    else:
        raise HTTPException(409, "Источник Kinescope не настроен для этого аккаунта")
    with connect() as db:
        workers = worker_ids(db, data.worker_ids, account)
        db.execute("""INSERT INTO jobs(id,owner,name,range_start,range_end,cursor_id,missing_cursor,
             block_size,threads,timeout,retries,scan_rps,download_rps,max_downloads,stop_missing,max_seconds,source,mode)
             VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
             [jid, account["id"], data.name.strip(), low, high, low, low, data.block_size, data.threads,
              data.timeout, data.retries, data.scan_rps, data.download_rps, data.max_downloads,
              data.stop_missing, data.max_seconds, source_kind, data.mode])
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


@router.get("/api/jobs")
def jobs(account=Depends(user), offset: int = 0):
    with connect() as db:
        rows = db.execute("SELECT * FROM jobs WHERE (owner=%s OR %s) ORDER BY created_at DESC LIMIT 50 OFFSET %s",
                          [account["id"], account["role"] == "administrator", max(0, offset)]).fetchall()
        return [job_view(db, job) for job in rows]


@router.get("/api/jobs/{job_id}")
def get_job(job_id: UUID, account=Depends(user)):
    with connect() as db:
        return job_view(db, own_job(db, job_id, account))


@router.patch("/api/jobs/{job_id}")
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
        update_fields(db, "jobs", job_id, changes)
        audit(db, account["id"], "update_job", job=job_id)
    return {"ok": True}


@router.post("/api/jobs/{job_id}/retry-errors")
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
            scheduler.requeue(db, ticket, excluded={}, priority=0)
            scheduler.update_item(db, job_id, ticket["payload"]["video_id"], "download_queued")
        failures = db.execute("""SELECT i.external_id FROM items i WHERE i.job_id=%s AND i.status='failed'
                                 AND i.check_status='failed' LIMIT 1000""", [job_id]).fetchall()
        for failure in failures:
            video = failure["external_id"]
            cid = uuid4()
            db.execute("""INSERT INTO range_chunks(id,job_id,range_start,range_end,next_id,recheck)
                          VALUES (%s,%s,%s,%s,%s,true)""", [cid, job_id, video, video, video])
            scheduler.add_ticket(db, cid, job_id, "scan", {"range_start": video, "range_end": video})
            db.execute("UPDATE items SET status='pending',check_status=NULL WHERE job_id=%s AND external_id=%s",
                       [job_id, video])
        count = len(tickets) + len(failures)
        if count:
            db.execute("UPDATE jobs SET state='running',ended_at=NULL WHERE id=%s", [job_id])
        audit(db, account["id"], "retry_errors", job=job_id)
    return {"count": count}


@router.post("/api/jobs/{job_id}/{action}")
def transition(job_id: UUID, action: str, account=Depends(operator)):
    with connect() as db:
        lock_scheduler(db)
        job = own_job(db, job_id, account)
        target = TRANSITIONS.get(action, {}).get(job["state"])
        if not target:
            raise HTTPException(409, "Переход между состояниями недоступен")
        if action == "stop":
            scheduler.stop(db, job_id, "manual")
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


@router.get("/api/jobs/{job_id}/items")
def items(job_id: UUID, status: str = "", after: int = -1, account=Depends(user)):
    with connect() as db:
        own_job(db, job_id, account)
        rows = item_rows(db, job_id, status, max(-1, min(after, MAX_ID)), 100)
    return [{**row, "external_id": str(row["external_id"])} for row in rows]


@router.get("/api/jobs/{job_id}/export")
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


@router.get("/api/jobs/{job_id}/events")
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
