"""Worker inventory, provisioning and monitoring."""

from datetime import timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from psycopg.errors import UniqueViolation

from .. import provision, scheduler
from ..auth import collection_owner, operator, own_worker, user
from ..db import audit, connect, lock_scheduler, update_fields
from ..domain import HEARTBEAT_SECONDS, digest, storage_root, token, utcnow
from ..models import WorkerProvision, WorkerSettings


router = APIRouter()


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
    return {**safe, "online": bool(online), "healthy": scheduler.healthy(worker), "alerts": alerts,
            "active": active, "errors": errors}


@router.get("/api/workers")
def workers(owner_id: UUID | None = None, account=Depends(user)):
    owner = collection_owner(owner_id, account)
    with connect() as db:
        records = db.execute("""SELECT * FROM workers WHERE (%s::uuid IS NULL OR owner=%s)
                                ORDER BY name, id""", [owner, owner]).fetchall()
        return [{**worker_view(db, worker), "owned": worker["owner"] == account["id"]} for worker in records]


@router.get("/api/workers/{worker_id}")
def get_worker(worker_id: UUID, account=Depends(user)):
    with connect() as db:
        return worker_view(db, own_worker(db, worker_id, account))


@router.get("/api/workers/{worker_id}/metrics")
def worker_metrics(worker_id: UUID, account=Depends(user)):
    with connect() as db:
        own_worker(db, worker_id, account)
        return db.execute("""SELECT recorded_at,data FROM worker_metrics
                             WHERE worker_id=%s ORDER BY recorded_at DESC LIMIT 300""", [worker_id]).fetchall()


@router.get("/api/workers/{worker_id}/events")
def worker_events(worker_id: UUID, account=Depends(user)):
    with connect() as db:
        own_worker(db, worker_id, account)
        return db.execute("SELECT * FROM events WHERE worker_id=%s ORDER BY id DESC LIMIT 200", [worker_id]).fetchall()


@router.patch("/api/workers/{worker_id}")
def patch_worker(worker_id: UUID, data: WorkerSettings, account=Depends(operator)):
    with connect() as db:
        lock_scheduler(db)
        own_worker(db, worker_id, account)
        update_fields(db, "workers", worker_id, data.model_dump(exclude_unset=True))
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


@router.post("/api/workers", status_code=202)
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


@router.post("/api/workers/{worker_id}/provision", status_code=202)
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


@router.get("/api/workers/{worker_id}/health")
def worker_health(worker_id: UUID, account=Depends(user)):
    with connect() as db:
        view = worker_view(db, own_worker(db, worker_id, account))
    heartbeat = view["heartbeat"]
    return {"online": view["online"], "ready": view["enabled"] and view["healthy"],
            "heartbeat": heartbeat, "heartbeat_age_seconds": max(0, (utcnow()-heartbeat).total_seconds()) if heartbeat else None,
            "alerts": view["alerts"]}
