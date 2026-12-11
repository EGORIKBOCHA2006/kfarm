"""Video catalog and manual download operations."""

from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException

from .. import scheduler
from ..auth import collection_owner, operator, own_job, user
from ..db import audit, connect, event, lock_scheduler
from ..domain import MAX_ID


router = APIRouter()


@router.get("/api/videos")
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


@router.post("/api/jobs/{job_id}/videos/{video}/download")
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
            scheduler.add_ticket(db, did, job_id, "download", {"video_id": video, "metadata": found["data"]})
        else:
            ticket = db.execute("""SELECT t.* FROM downloads d JOIN tickets t ON d.id=t.id
                                 WHERE d.job_id=%s AND d.external_id=%s""", [job_id, video]).fetchone()
            if ticket and ticket["state"] == "cancelled":
                db.execute("UPDATE tickets SET retries=0 WHERE id=%s", [ticket["id"]])
                scheduler.requeue(db, ticket, excluded={}, priority=0)
                queued = True
        if queued:
            scheduler.update_item(db, job_id, video, "download_queued")
            db.execute("UPDATE jobs SET state='running',ended_at=NULL WHERE id=%s", [job_id])
    return {"queued": queued}


@router.post("/api/jobs/{job_id}/videos/{video}/cancel")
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
        scheduler.update_item(db, job_id, video, "cancelled")
        event(db, "cancel_download", "cancelled", job=job_id, worker=ticket["worker_id"], external_id=video)
        audit(db, account["id"], "cancel_download", job=job_id)
    return {"cancelled": True}


@router.delete("/api/jobs/{job_id}/videos/{video}")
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
