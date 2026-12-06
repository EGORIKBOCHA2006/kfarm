from datetime import timedelta
from uuid import uuid4

from .db import Jsonb, event, lock_scheduler
from .domain import LEASE_SECONDS, HEARTBEAT_SECONDS, MAX_ID, block_end, retry_delay, utcnow, file_path

CHECK_RESULTS = {"not_found", "forbidden", "found", "skipped", "failed"}
TEMP_ERRORS = {"timeout", "network", "rate_limited", "upstream", "interrupted"}
TERMINAL = ("done", "cancelled")


def send(db, ticket):
    envelope = {
        "version": 1, "ticket_id": str(ticket["id"]), "generation": ticket["generation"],
        "job_id": str(ticket["job_id"]), "kind": ticket["kind"], **ticket["payload"],
    }
    db.execute("""INSERT INTO outbox(ticket_id,generation,available_at,payload,priority)
                  VALUES (%s,%s,%s,%s,%s)""",
               [ticket["id"], ticket["generation"], ticket["available_at"], Jsonb(envelope), ticket["priority"]])


def add_ticket(db, identity, job, kind, payload):
    ticket = db.execute("""INSERT INTO tickets(id,job_id,kind,state,payload)
                        VALUES (%s,%s,%s,'publishing',%s) RETURNING *""",
                        [identity, job, kind, Jsonb(payload)]).fetchone()
    send(db, ticket)


def requeue(db, ticket, *, delay=0, excluded=None, priority=None, retry=False, prefer=None):
    ready_at = utcnow() + timedelta(seconds=delay)
    prefer_until = ready_at + timedelta(seconds=6) if prefer else None
    updated = db.execute("""
        UPDATE tickets SET state='publishing', generation=generation+1, worker_id=NULL, leased_at=NULL,
        lease_expires_at=NULL, available_at=%s, excluded_workers=%s, priority=%s, retries=retries+%s,
        front_order=CASE WHEN %s THEN nextval('ticket_front_order') ELSE front_order END,
        preferred_worker=%s,prefer_until=%s
        WHERE id=%s RETURNING *
    """, [ready_at, Jsonb(excluded if excluded is not None else ticket["excluded_workers"]),
          ticket["priority"] if priority is None else priority, int(retry), priority == 2, prefer, prefer_until, ticket["id"]]).fetchone()
    send(db, updated)


def update_item(db, job, video, status, check=None, http=None, duration=None, retries=0):
    db.execute("""
      INSERT INTO items(job_id,external_id,status,check_status,http_status,check_ms,retry_count,checked_at)
      VALUES (%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN clock_timestamp() END)
      ON CONFLICT(job_id,external_id) DO UPDATE SET status=EXCLUDED.status,
       check_status=coalesce(EXCLUDED.check_status,items.check_status),
       http_status=coalesce(EXCLUDED.http_status,items.http_status),
       check_ms=coalesce(EXCLUDED.check_ms,items.check_ms), checked_at=coalesce(EXCLUDED.checked_at,items.checked_at),
       retry_count=greatest(EXCLUDED.retry_count,items.retry_count), updated_at=clock_timestamp()
    """, [job, video, status, check, http, duration, retries, check is not None])


def stop(db, job_id, reason):
    db.execute("UPDATE jobs SET state='stopped',ended_at=now(),stop_reason=%s WHERE id=%s", [reason, job_id])
    db.execute("""UPDATE download_attempts a SET ended_at=now(),outcome='cancelled' FROM tickets t
                  WHERE a.download_id=t.id AND a.epoch=t.epoch AND t.job_id=%s AND a.ended_at IS NULL""", [job_id])
    db.execute("""UPDATE tickets SET state='cancelled',lease_expires_at=NULL
                  WHERE job_id=%s AND state NOT IN ('done','cancelled')""", [job_id])
    db.execute("""UPDATE items SET status='cancelled' WHERE job_id=%s
                  AND status IN ('pending','checking','found','download_queued','downloading','retry_wait','rate_limited')""",
               [job_id])


def claim(db, worker):
    lock_scheduler(db)
    worker = db.execute("SELECT * FROM workers WHERE id=%s AND token_hash=%s",
                        [worker["id"], worker["token_hash"]]).fetchone()
    if not worker:
        return None
    if not worker["enabled"] or not healthy(worker):
        return None
    worker_id = worker["id"]
    ticket = db.execute("""
        SELECT t.*,j.threads,j.timeout,j.max_downloads,j.source FROM tickets t JOIN jobs j ON j.id=t.job_id
        JOIN job_workers jw ON jw.job_id=j.id AND jw.worker_id=%s
        WHERE j.state='running' AND (j.source='catalog' OR %s)
        AND (coalesce(t.payload->'metadata'->>'delivery','file') <> 'hls' OR %s)
        AND t.state IN ('ready','publishing') AND t.available_at<=now()
        AND (j.backoff_until IS NULL OR j.backoff_until<=now())
        AND (t.excluded_workers->>%s IS NULL OR (t.excluded_workers->>%s)::timestamptz<=now())
        AND (t.prefer_until IS NULL OR t.prefer_until<=now() OR t.preferred_worker=jw.worker_id
             OR NOT EXISTS (SELECT 1 FROM workers preferred JOIN job_workers members ON members.worker_id=preferred.id
                WHERE preferred.id=t.preferred_worker AND members.job_id=t.job_id AND preferred.enabled
                AND preferred.heartbeat>now()-make_interval(secs=>%s)))
        AND (SELECT count(*) FROM tickets x WHERE x.worker_id=jw.worker_id AND x.state='leased')
              < coalesce(%s,j.threads)
        AND (t.kind='scan' OR (SELECT count(*) FROM tickets x WHERE x.job_id=j.id
                  AND x.kind='download' AND x.state='leased') < j.max_downloads)
        ORDER BY t.priority DESC,t.front_order DESC,t.sequence LIMIT 1
    """, [worker_id, worker["version"] in {"2", "3"}, worker["version"] == "3", str(worker_id), str(worker_id), 2 * HEARTBEAT_SECONDS, worker["threads"]]).fetchone()
    if not ticket or ticket["state"] != "ready":
        return None
    lease = db.execute("""
        UPDATE tickets SET state='leased',worker_id=%s,epoch=epoch+1,leased_at=clock_timestamp(),
        lease_expires_at=clock_timestamp()+make_interval(secs=>%s)
        WHERE id=%s RETURNING epoch,lease_expires_at
    """, [worker_id, LEASE_SECONDS, ticket["id"]]).fetchone()
    db.execute("UPDATE workers SET last_grant=now() WHERE id=%s", [worker_id])
    payload = dict(ticket["payload"])
    chunk = None
    if ticket["kind"] == "scan":
        chunk = ticket["id"]
        payload.update(db.execute("SELECT next_id,range_end FROM range_chunks WHERE id=%s", [chunk]).fetchone())
        if payload["next_id"] > payload["range_end"]:
            raise RuntimeError("invalid cursor")
    else:
        db.execute("INSERT INTO download_attempts(download_id,epoch,worker_id) VALUES (%s,%s,%s)",
                   [ticket["id"], lease["epoch"], worker_id])
        update_item(db, ticket["job_id"], payload["video_id"], "downloading")
    event(db, "lease", ticket["kind"], ticket["job_id"], worker_id, chunk, payload.get("video_id"))
    return {"ticket_id": ticket["id"], "job_id": ticket["job_id"], "kind": ticket["kind"],
            "timeout": ticket["timeout"], "source": ticket["source"], **payload, **lease}


def healthy(worker):
    metrics = worker["metrics"]
    return bool(worker["heartbeat"] and worker["heartbeat"] > utcnow() - timedelta(seconds=2 * HEARTBEAT_SECONDS)
                and worker["version"] in {"1", "2", "3"}
                and metrics.get("ram_free", 0) >= worker["min_ram_bytes"]
                and metrics.get("disk_free", 0) > worker["min_disk_bytes"]
                and metrics.get("cpu", 100) < 98 and metrics.get("ram_percent", 100) < 98)


def lease_record(db, worker_id, ticket_id, epoch):
    return db.execute("""
       SELECT t.*, j.state AS job_state,j.source,j.mode,j.timeout,j.retries AS max_retries,j.range_end,j.stop_missing
       FROM tickets t JOIN jobs j ON j.id=t.job_id WHERE t.id=%s AND t.worker_id=%s AND t.epoch=%s
       AND t.lease_expires_at>clock_timestamp() AND t.state='leased' AND j.state IN ('running','pausing')
       AND EXISTS (SELECT 1 FROM job_workers x WHERE x.job_id=j.id AND x.worker_id=t.worker_id)
       AND EXISTS (SELECT 1 FROM workers w WHERE w.id=t.worker_id AND w.enabled)
    """, [ticket_id, worker_id, epoch]).fetchone()


def penalty(db, job, after):
    db.execute("""UPDATE jobs SET load_penalty=least(load_penalty+1,5),backoff_until=greatest(
                  backoff_until,clock_timestamp()+make_interval(secs=>%s)) WHERE id=%s""", [after, job])


def cooldown(db, after):
    db.execute("""INSERT INTO rate_clock(key,next_at) VALUES ('site_backoff',clock_timestamp()+make_interval(secs=>%s))
        ON CONFLICT(key) DO UPDATE SET next_at=greatest(rate_clock.next_at,EXCLUDED.next_at)""", [after])


def scan_progress(db, ticket, data):
    jid, tid, wid = ticket["job_id"], ticket["id"], ticket["worker_id"]
    chunk = db.execute("SELECT * FROM range_chunks WHERE id=%s", [tid]).fetchone()
    video = data.external_id
    if video < chunk["next_id"] and video >= chunk["range_start"]:
        return "duplicate"
    if video != chunk["next_id"] or video > chunk["range_end"]:
        return "conflict"
    status = data.status
    if ticket["source"] == "catalog" or data.http_status is not None or status != "not_found":
        db.execute("INSERT INTO request_metrics(job_id,stage,http_status,duration_ms) VALUES (%s,'scan',%s,%s)",
                   [jid, data.http_status, data.duration_ms])
    attempt = ticket["retries"] + 1
    if status in TEMP_ERRORS:
        wait = retry_delay(attempt, data.retry_after)
        if status in {"rate_limited", "upstream"}:
            penalty(db, jid, wait)
            if status == "rate_limited":
                cooldown(db, wait)
        if attempt <= ticket["max_retries"]:
            update_item(db, jid, video, "rate_limited" if status == "rate_limited" else "retry_wait",
                        http=data.http_status, duration=data.duration_ms, retries=attempt)
            event(db, "check", "retry_wait", jid, wid, tid, video, status, component="agent")
            requeue(db, ticket, delay=wait, retry=True)
            return "released"
        status = "failed"
    if status not in CHECK_RESULTS:
        return "conflict"
    metadata = data.metadata
    update_item(db, jid, video, status, status, data.http_status, data.duration_ms, ticket["retries"])
    if metadata:
        info = metadata.model_dump()
        db.execute("INSERT INTO media_metadata(job_id,external_id,data) VALUES (%s,%s,%s)",
                   [jid, video, Jsonb(info)])
        if status == "found" and info["download_allowed"] and ticket["mode"] == "download":
            did = uuid4()
            db.execute("INSERT INTO downloads VALUES (%s,%s,%s)", [did, jid, video])
            add_ticket(db, did, jid, "download", {"video_id": video, "metadata": info})
            update_item(db, jid, video, "download_queued")
    db.execute("UPDATE range_chunks SET next_id=%s,updated_at=now() WHERE id=%s", [video+1, tid])
    db.execute("UPDATE jobs SET last_progress=now() WHERE id=%s", [jid])
    next_state = "done" if video == chunk["range_end"] else "leased"
    db.execute("UPDATE tickets SET retries=0,state=%s WHERE id=%s", [next_state, tid])
    if status in {"failed", "forbidden", "skipped"}:
        event(db, "check", status, jid, wid, tid, video, data.status, component="agent")
    if ticket["stop_missing"]:
        advance_missing(db, jid, ticket["stop_missing"])
    return next_state


def advance_missing(db, jid, threshold):
    row = db.execute("SELECT missing_cursor,missing_count FROM jobs WHERE id=%s", [jid]).fetchone()
    cursor, count = row["missing_cursor"], row["missing_count"]
    for result in db.execute("""SELECT external_id,check_status FROM items WHERE job_id=%s AND external_id>=%s
                               ORDER BY external_id LIMIT 10000""", [jid, cursor]):
        if result["external_id"] != cursor or not result["check_status"]:
            break
        count = count + 1 if result["check_status"] == "not_found" else 0
        cursor += 1
        if count >= threshold:
            stop(db, jid, "consecutive_missing")
            event(db, "stop", "consecutive_missing", jid)
            break
    db.execute("UPDATE jobs SET missing_cursor=%s,missing_count=%s WHERE id=%s", [cursor, count, jid])


def release_download(db, ticket, data, expired=False):
    worker, tid, jid = ticket["worker_id"], ticket["id"], ticket["job_id"]
    payload = ticket["payload"]
    video, metadata = payload["video_id"], payload["metadata"]
    code = "lease_expired" if expired else data.status
    downloaded = 0 if expired else data.bytes
    worker_config = db.execute("SELECT storage_path FROM workers WHERE id=%s", [worker]).fetchone()
    if not expired and code not in {"memory", "disk"}:
        elapsed = min(2147483647, round((utcnow() - ticket["leased_at"]).total_seconds() * 1000))
        http = data.http_status
        db.execute("INSERT INTO request_metrics(job_id,stage,http_status,duration_ms) VALUES (%s,'download',%s,%s)",
                   [jid, http, elapsed])
    if code in {"rate_limited", "upstream"}:
        wait = retry_delay(ticket["retries"] + 1, data.retry_after)
        penalty(db, jid, wait)
        if code == "rate_limited":
            cooldown(db, wait)
    if code == "completed":
        expected_size = metadata["bytes"]
        if (downloaded <= 0 or not data.sha256 or (expected_size is not None and downloaded != expected_size)
                or (metadata.get("sha256") and data.sha256 != metadata["sha256"])
                or (metadata.get("provider_md5") and data.provider_md5 != metadata["provider_md5"])):
            return "conflict"
        path = str(file_path(video, metadata))
        db.execute("""INSERT INTO files(download_id,worker_id,storage_path,mime,bytes,sha256)
                      VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(download_id) DO NOTHING""",
                   [tid, worker, worker_config["storage_path"] + "/" + path, metadata["mime"], downloaded, data.sha256])
        db.execute("UPDATE tickets SET state='done' WHERE id=%s", [tid])
        status = "completed"
    elif code in {"disk", "memory"}:
        # Reinsert at the front for eligible workers and give the reporting worker time to recover.
        excluded = dict(ticket["excluded_workers"])
        excluded[str(worker)] = (utcnow() + timedelta(seconds=60)).isoformat()
        requeue(db, ticket, excluded=excluded, priority=2)
        status = "download_queued"
    elif expired or (code in TEMP_ERRORS and ticket["retries"] < ticket["max_retries"]):
        wait = 0 if expired else retry_delay(ticket["retries"] + 1, data.retry_after)
        requeue(db, ticket, delay=wait, retry=not expired, prefer=worker if not expired else None)
        status = "rate_limited" if code == "rate_limited" else "retry_wait"
    else:
        db.execute("UPDATE tickets SET state='done' WHERE id=%s", [tid])
        status = code if code in {"forbidden", "skipped"} else "failed"
    db.execute("""UPDATE download_attempts SET ended_at=now(),outcome=%s,downloaded_bytes=%s
                   WHERE download_id=%s AND epoch=%s""", [code, downloaded, tid, ticket["epoch"]])
    update_item(db, jid, video, status, retries=ticket["retries"])
    db.execute("UPDATE jobs SET last_progress=now() WHERE id=%s", [jid])
    event(db, "download", status, jid, worker, external_id=video, code=None if code == "completed" else code,
          component="agent" if not expired else "coordinator")
    return "done" if status in {"completed", "failed", "forbidden", "skipped"} else "released"


def tick(db):
    lock_scheduler(db)
    for ticket in db.execute("""SELECT t.* FROM tickets t JOIN workers w ON w.id=t.worker_id WHERE
        t.state='leased' AND (t.lease_expires_at<now() OR NOT w.enabled OR w.heartbeat IS NULL
        OR NOT EXISTS (SELECT 1 FROM job_workers jw WHERE jw.job_id=t.job_id AND jw.worker_id=w.id) OR w.heartbeat <
        now()-make_interval(secs=>%s)) LIMIT 200""", [2 * HEARTBEAT_SECONDS]):
        if ticket["kind"] == "download":
            release_download(db, ticket, None, expired=True)
        else:
            requeue(db, ticket)
            event(db, "lease", "returned", ticket["job_id"], ticket["worker_id"], ticket["id"], code="lease_expired")
    db.execute("""UPDATE jobs j SET state='paused' WHERE state='pausing'
       AND NOT EXISTS (SELECT 1 FROM tickets t WHERE t.job_id=j.id AND t.state='leased')""")
    for job in db.execute("""SELECT * FROM jobs WHERE state='running' ORDER BY last_progress NULLS FIRST,created_at"""):
        jid = job["id"]
        if job["max_seconds"] and utcnow() - job["started_at"] >= timedelta(seconds=job["max_seconds"]):
            stop(db, jid, "deadline")
            event(db, "stop", "deadline", jid)
            continue
        if job["backoff_until"] and job["backoff_until"] < utcnow() - timedelta(seconds=5) and job["load_penalty"]:
            db.execute("""UPDATE jobs SET load_penalty=load_penalty-1, backoff_until=now()
                          WHERE id=%s""", [jid])
        pending = db.execute("""SELECT count(*) AS total,count(*) FILTER(WHERE kind='scan') AS scans FROM tickets
                              WHERE job_id=%s AND state NOT IN ('done','cancelled')""", [jid]).fetchone()
        end = MAX_ID if job["range_end"] is None else job["range_end"]
        cursor = job["cursor_id"]
        if cursor > end and not pending["total"]:
            db.execute("UPDATE jobs SET state='completed',ended_at=now() WHERE id=%s", [jid])
            event(db, "complete", "completed", jid)
            continue
        workers = [w for w in db.execute("""SELECT w.* FROM job_workers jw JOIN workers w ON w.id=jw.worker_id
                                            WHERE jw.job_id=%s AND w.enabled""", [jid]) if healthy(w) and (job["source"] == "catalog" or w["version"] in {"2", "3"})]
        if job["range_end"] is None and not workers and utcnow() - job["started_at"] > timedelta(seconds=90):
            stop(db, jid, "no_workers")
            event(db, "stop", "no_workers", jid)
            continue
        target = min(256, sum(w["threads"] or job["threads"] for w in workers))
        for _ in range(max(0, target - pending["scans"]) if pending["total"] < 1000 else 0):
            if cursor > end:
                break
            last = block_end(cursor, end, job["block_size"])
            cid = uuid4()
            db.execute("INSERT INTO range_chunks(id,job_id,range_start,range_end,next_id) VALUES (%s,%s,%s,%s,%s)",
                       [cid, jid, cursor, last, cursor])
            add_ticket(db, cid, jid, "scan", {"range_start": cursor, "range_end": last})
            cursor = last + 1
        if cursor != job["cursor_id"]:
            db.execute("UPDATE jobs SET cursor_id=%s WHERE id=%s", [cursor, jid])
