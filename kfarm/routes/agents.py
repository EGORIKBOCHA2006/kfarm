"""Agent registration, leases, progress and catalog permissions."""

import os
import time
from datetime import timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from .. import scheduler
from ..auth import principal
from ..db import Jsonb, connect, event, lock_scheduler
from ..domain import HEARTBEAT_SECONDS, LEASE_SECONDS, utcnow
from ..models import Check, DownloadResult, FileProgress, Heartbeat, Lease, SourceCheck


router = APIRouter()


def beat(db, worker, data):
    wid, metrics = worker["id"], Jsonb(data.model_dump(exclude={"version"}))
    modified = db.execute("""UPDATE workers SET heartbeat=clock_timestamp(),version=%s,metrics=%s
                            WHERE id=%s AND token_hash=%s RETURNING id""",
                         [data.version, metrics, wid, worker["token_hash"]]).fetchone()
    if not modified:
        raise HTTPException(401, "Токен был заменён")
    db.execute("INSERT INTO worker_metrics(worker_id,data) VALUES (%s,%s)", [wid, metrics])
    db.execute("DELETE FROM worker_metrics WHERE worker_id=%s AND recorded_at<now()-interval '24 hours'", [wid])


@router.post("/api/workers/register")
def register(worker_id: UUID, data: Heartbeat, worker=Depends(principal)):
    with connect() as db:
        beat(db, worker, data)
        event(db, "register", "online", worker=worker_id, component="agent")
    return agent_config(worker)


def agent_config(worker):
    return {"heartbeat": HEARTBEAT_SECONDS, "lease_seconds": LEASE_SECONDS,
            "min_disk": worker["min_disk_bytes"], "min_ram": worker["min_ram_bytes"]}


@router.post("/api/workers/{worker_id}/heartbeat")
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


@router.post("/api/workers/{worker_id}/lease")
def lease(worker_id: UUID, worker=Depends(principal)):
    with connect() as db:
        work = scheduler.claim(db, worker)
    return work if work else Response(status_code=204)


def active(db, worker, data, kind=None):
    lock_scheduler(db)
    if not db.execute("SELECT 1 FROM workers WHERE id=%s AND token_hash=%s",
                      [worker["id"], worker["token_hash"]]).fetchone():
        raise HTTPException(401, "Токен был заменён")
    record = scheduler.lease_record(db, worker["id"], data.ticket_id, data.epoch)
    if record and (kind is None or record["kind"] == kind):
        return record
    done = db.execute("""SELECT kind FROM tickets WHERE id=%s AND worker_id=%s AND epoch=%s AND state='done'""",
                      [data.ticket_id, worker["id"], data.epoch]).fetchone()
    if done and (kind is None or done["kind"] == kind):
        return None
    raise HTTPException(409, "Аренда завершена")


@router.post("/api/workers/{worker_id}/progress")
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
        state = scheduler.scan_progress(db, record, data) if record else "duplicate"
        if state == "conflict":
            raise HTTPException(409, "Устаревшая контрольная точка блока")
    return {"state": state}


def download_result(worker, data):
    with connect() as db:
        record = active(db, worker, data, "download")
        state = scheduler.release_download(db, record, data) if record else "duplicate"
        if state == "conflict":
            raise HTTPException(409, "Размер или контрольная сумма не совпадают")
    return {"state": state}


@router.post("/api/workers/{worker_id}/complete")
def complete(worker_id: UUID, data: DownloadResult, worker=Depends(principal)):
    if data.status != "completed":
        raise HTTPException(422, "Ожидается завершённая загрузка")
    return download_result(worker, data)


@router.post("/api/workers/{worker_id}/fail")
def fail(worker_id: UUID, data: DownloadResult, worker=Depends(principal)):
    if data.status == "completed":
        raise HTTPException(422, "Ожидается ошибка загрузки")
    return download_result(worker, data)


@router.post("/api/workers/{worker_id}/file-progress")
def file_progress(worker_id: UUID, data: FileProgress, worker=Depends(principal)):
    with connect() as db:
        record = active(db, worker, data, "download")
        if record:
            db.execute("""UPDATE download_attempts SET downloaded_bytes=%s,phase=coalesce(%s,phase) WHERE download_id=%s AND epoch=%s""",
                       [min(data.bytes, record["payload"]["metadata"].get("bytes") or data.bytes), data.phase, data.ticket_id, data.epoch])
    return {"ok": True}


@router.post("/api/workers/{worker_id}/permit")
def permit(worker_id: UUID, data: Lease, worker=Depends(principal)):
    return request_permit(worker_id, data, worker)


def request_permit(worker_id, data, worker):
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(790381)")
        ticket = scheduler.lease_record(db, worker_id, data.ticket_id, data.epoch)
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
        return None, None, None
    provider = request.app.state.kinescope
    account = db.execute("""SELECT u.username FROM jobs j JOIN users u ON u.id=j.owner WHERE j.id=%s""",
                         [record["job_id"]]).fetchone()
    username = account["username"]
    if record["source"] != "kinescope" or provider is None or not provider.allows_account(username):
        raise HTTPException(409, "Источник Kinescope недоступен для этой аренды")
    return provider, record, username


@router.post("/api/workers/{worker_id}/kinescope/check")
def kinescope_check(worker_id: UUID, data: SourceCheck, request: Request, worker=Depends(principal)):
    with connect() as db:
        provider, record, username = kinescope_context(db, request, worker, data, "scan")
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
    report, _ = provider.inspect(data.external_id, record["timeout"], account=username)
    checked = Check(**data.model_dump(), **report, duration_ms=min(1200000, round((time.monotonic() - start) * 1000)))
    with connect() as db:
        current = active(db, worker, data, "scan")
        state = scheduler.scan_progress(db, current, checked) if current else "done"
        if state == "conflict":
            raise HTTPException(409, "Устаревшая контрольная точка блока")
    return {"state": state}


@router.post("/api/workers/{worker_id}/kinescope/link")
def kinescope_link(worker_id: UUID, data: Lease, request: Request, worker=Depends(principal)):
    with connect() as db:
        provider, record, username = kinescope_context(db, request, worker, data, "download")
        if not record:
            return {"status": "failed"}
    permit_result = request_permit(worker_id, data, worker)
    if permit_result["wait"]:
        return permit_result
    report, link = provider.inspect(record["payload"]["video_id"], record["timeout"], account=username)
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
