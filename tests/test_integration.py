import os
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from kfarm.api import HASHER, app
from kfarm.db import connect, migrate
from kfarm.domain import digest, token

pytestmark = pytest.mark.skipif(os.getenv("KFARM_TEST_INTEGRATION") != "1", reason="requires PostgreSQL and RabbitMQ")


def eventually(action, seconds=18):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := action():
            return result
        time.sleep(0.15)
    raise AssertionError("timed out")


def headers(secret):
    return {"Authorization": "Bearer " + secret}


def user(role="administrator"):
    uid = uuid4()
    name = "test-" + uid.hex[:12]
    password = token()
    with connect() as db:
        db.execute("INSERT INTO users VALUES (%s,%s,%s)", [uid, name, HASHER.hash(password)])
        db.execute("INSERT INTO user_roles VALUES (%s,%s)", [uid, role])
    return uid, name, password


def worker(owner, title, threads=1):
    wid, secret = uuid4(), token()
    with connect() as db:
        db.execute("""INSERT INTO workers(id,owner,name,storage_path,min_disk_bytes,min_ram_bytes,threads,request_rps,token_hash)
                      VALUES (%s,%s,%s,'/srv/kfarm',10,10,%s,100,%s)""",
                   [wid, owner, title, threads, digest(secret)])
    return str(wid), headers(secret)


def metrics(disk_free=1000000000, ram_free=1000000000):
    return dict(cpu=5, ram_percent=15, ram_free=ram_free, disk_free=disk_free, disk_total=1000000000, ram_total=1000000000,
                swap_used=0, net_rx=0, net_tx=0, disk_read=0, disk_write=0, load=0, open_files=10,
                active_connections=2, uptime=200, inflight=0, version="1")


def lease(client, wid, auth):
    response = client.post(f"/api/workers/{wid}/lease", headers=auth)
    assert response.status_code in {200, 204}, response.text
    return response.json() if response.status_code == 200 else None


def login(client, account, remote):
    uid, name, secret = account
    response = client.post("/api/login", json={"username": name, "password": secret})
    assert response.status_code == 200, response.text
    return uid, headers(response.json()["token"])


def create(client, auth, ids, scope="[1,3]", **fields):
    response = client.post("/api/jobs", headers=auth, json={
        "name": "Проверка", "range": scope, "worker_ids": ids, **{"block_size": 1, **fields}
    })
    assert response.status_code == 201, response.text
    jid = response.json()["id"]
    assert client.post(f"/api/jobs/{jid}/start", headers=auth).status_code == 200
    return jid


def test_requeue_duplicate_isolation_restart_and_expiry():
    migrate()
    account, stranger, readonly = user(), user("operator"), user("viewer")
    a, ah = worker(account[0], "Первый")
    b, bh = worker(account[0], "Второй")
    c, ch = worker(account[0], "Третий")
    with TestClient(app, client=("reader", 55550)) as unauthorized:
        _, viewer_auth = login(unauthorized, readonly, "reader")
        assert unauthorized.post("/api/jobs", headers=viewer_auth, json={
            "name": "x", "range": "0", "worker_ids": [a]
        }).status_code == 403
    with TestClient(app, client=("tenant-a", 55550)) as client:
        _, auth = login(client, account, "tenant-a")
        assert client.get("/api/workers").status_code == 401
        assert client.post("/api/jobs", headers={**auth, "Origin": "https://foreign.invalid"},
                           json={"name": "x", "range": "0", "worker_ids": [a]}).status_code == 403
        assert client.get("/api/workers", headers=auth).json()[0].get("token_hash") is None
        with TestClient(app, client=("tenant-b", 55551)) as other:
            _, oth = login(other, stranger, "tenant-b")
            assert other.get("/api/workers", headers=oth).json() == []
            assert other.get("/api/workers/" + a, headers=oth).status_code == 404
        for wid, secret in ((a, ah), (b, bh), (c, ch)):
            assert client.post("/api/workers/register", params={"worker_id": wid}, headers=secret,
                               json=metrics(disk_free=0 if wid == c else 10**9)).status_code == 200
        assert client.post(f"/api/workers/{b}/heartbeat", headers=ah, json=metrics()).status_code == 401
        jid = create(client, auth, [a, b, c], "[1,4]")
        checksum = "a" * 64
        metadata = {"title": "<script>fixture</script>", "download_allowed": True, "mime": "video/mp4",
                    "bytes": 100, "sha256": checksum}
        for expected in [1, 2]:
            job = eventually(lambda: lease(client, a, ah))
            assert job["next_id"] == expected
            data = {"ticket_id": job["ticket_id"], "epoch": job["epoch"], "external_id": expected,
                    "status": "found", "http_status": 200, "metadata": metadata}
            report_path = f"/api/workers/{a}/progress"
            assert client.post(report_path, headers=ah, json=data).json()["state"] == "done"
            assert client.post(report_path, headers=ah, json=data).json()["state"] == "duplicate"
        first = eventually(lambda: lease(client, a, ah))
        assert first["video_id"] == 1
        first_key = {"ticket_id": first["ticket_id"], "epoch": first["epoch"]}
        result = client.post(f"/api/workers/{a}/fail", headers=ah, json={**first_key, "status": "memory"})
        assert result.json()["state"] == "released", result.text
        assert lease(client, c, ch) is None
        returned = eventually(lambda: lease(client, b, bh))
        assert returned["video_id"] == 1
        assert returned["metadata"]["title"] == metadata["title"]
        assert returned["epoch"] == first["epoch"] + 1
        assert client.post(f"/api/workers/{a}/complete", headers=ah,
                           json={**first_key, "status": "completed", "sha256": checksum, "bytes": 100}).status_code == 409
        returned_key = {"ticket_id": returned["ticket_id"], "epoch": returned["epoch"]}
        body = {**returned_key, "status": "completed", "sha256": checksum, "bytes": 100}
        for state in ("done", "duplicate"):
            reply = client.post(f"/api/workers/{b}/complete", headers=bh, json=body)
            assert reply.json()["state"] == state, reply.text
        verify = client.get(f"/api/jobs/{jid}/items", headers=auth).json()
        assert verify[0]["status"] == "completed"
        assert verify[0]["worker"] == "Второй"
        with connect() as db:
            assert db.execute("""SELECT count(*) n FROM files f JOIN downloads d ON f.download_id=d.id
                                 WHERE d.job_id=%s""", [jid]).fetchone()["n"] == 1
            published = db.execute("""SELECT payload,priority,published_at FROM outbox WHERE ticket_id=%s
                                      ORDER BY generation DESC LIMIT 1""", [first["ticket_id"]]).fetchone()
            assert published["priority"] == 2 and published["published_at"]
            assert published["payload"]["video_id"] == 1
        assert client.post(f"/api/jobs/{jid}/pause", headers=auth).status_code == 200
        assert lease(client, a, ah) is None
        eventually(lambda: client.get(f"/api/jobs/{jid}", headers=auth).json()["state"] == "paused")
        assert client.post(f"/api/jobs/{jid}/resume", headers=auth).status_code == 200
        next_work = eventually(lambda: lease(client, b, bh))
        if next_work["kind"] == "download":
            reply = client.post(f"/api/workers/{b}/fail", headers=bh, json={
                "ticket_id": next_work["ticket_id"], "epoch": next_work["epoch"], "status": "failed"
            })
            assert reply.json()["state"] == "done"
            next_work = eventually(lambda: lease(client, b, bh))
        assert next_work["kind"] == "scan"
        renewed = client.post(f"/api/workers/{b}/heartbeat", headers=bh, json=metrics()).json()["active"]
        assert any(row["ticket_id"] == next_work["ticket_id"] for row in renewed)
        with connect() as db:
            db.execute("UPDATE tickets SET lease_expires_at=now()-interval '1 second' WHERE id=%s", [next_work["ticket_id"]])
    with TestClient(app, client=("tenant-a", 55550)) as restarted:
        restarted.post(f"/api/workers/{a}/heartbeat", headers=ah, json=metrics())
        # Preserve only the returned block as eligible for A while the prior download waits.
        recaptured = eventually(lambda: lease(restarted, a, ah))
        assert recaptured["ticket_id"] == next_work["ticket_id"]
        assert recaptured["epoch"] == next_work["epoch"] + 1
        assert restarted.get(f"/api/jobs/{jid}", headers=auth).json()["done"] == 1
        assert restarted.post(f"/api/jobs/{jid}/stop", headers=auth).json()["state"] == "stopped"
        assert restarted.post(f"/api/workers/{a}/permit", headers=ah,
                              json={"ticket_id": recaptured["ticket_id"], "epoch": recaptured["epoch"]}).status_code == 409


def test_retry_after_stops_new_http_permits():
    migrate()
    account = user()
    server, secret = worker(account[0], "Первый", threads=2)
    with TestClient(app, client=("rate-test", 55550)) as client:
        _, auth = login(client, account, "rate-test")
        registration = client.post("/api/workers/register", params={"worker_id": server}, headers=secret, json=metrics())
        assert registration.status_code == 200
        jid = create(client, auth, [server], "[70,71]")
        first, second = (eventually(lambda: lease(client, server, secret)) for _ in range(2))
        lease_data = lambda work: {key: work[key] for key in ("ticket_id", "epoch")}
        limited = client.post(f"/api/workers/{server}/progress", headers=secret, json={
            **lease_data(first), "external_id": first["next_id"], "status": "rate_limited",
            "retry_after": 3, "http_status": 429
        })
        assert limited.json()["state"] == "released"
        grant = client.post(f"/api/workers/{server}/permit", headers=secret, json=lease_data(second))
        assert grant.json()["wait"] > 2
        summary = client.get(f"/api/jobs/{jid}", headers=auth).json()
        assert summary["load_penalty"] == 1
        assert summary["http_statuses"] == {"429": 1}
        client.post(f"/api/jobs/{jid}/stop", headers=auth).raise_for_status()


def test_scan_only_catalog_and_later_download():
    migrate()
    account = user("operator")
    stranger = user("operator")
    server, secret = worker(account[0], "Проверка каталога")
    with TestClient(app, client=("scan-only", 55550)) as client:
        _, auth = login(client, account, "scan-only")
        client.post("/api/workers/register", params={"worker_id": server}, headers=secret, json=metrics()).raise_for_status()
        jid = create(client, auth, [server], "[15,15]", mode="scan")
        work = eventually(lambda: lease(client, server, secret))
        result = client.post(f"/api/workers/{server}/progress", headers=secret, json={
            "ticket_id": work["ticket_id"], "epoch": work["epoch"], "external_id": 15,
            "status": "found", "metadata": {"title": "Available", "download_allowed": True,
                "mime": "video/mp4", "bytes": 10, "sha256": "a"*64}
        })
        result.raise_for_status()
        row = next(row for row in client.get("/api/videos", headers=auth).json() if row["job_id"] == jid)
        assert row["status"] == "found" and row["host"] is None
        assert lease(client, server, secret) is None
        with TestClient(app, client=("scan-stranger", 55550)) as other:
            _, outsider = login(other, stranger, "scan-stranger")
            assert other.get("/api/videos", headers=outsider).json() == []
        client.post(f"/api/jobs/{jid}/videos/15/download", headers=auth).raise_for_status()
        cancel_url = f"/api/jobs/{jid}/videos/15/cancel"
        client.post(cancel_url, headers=auth).raise_for_status()
        assert lease(client, server, secret) is None
        client.post(f"/api/jobs/{jid}/videos/15/download", headers=auth).raise_for_status()
        download = eventually(lambda: lease(client, server, secret))
        client.post(cancel_url, headers=auth).raise_for_status()
        stale = client.post(f"/api/workers/{server}/complete", headers=secret, json={
            "ticket_id": download["ticket_id"], "epoch": download["epoch"], "status": "completed",
            "bytes": 10, "sha256": "a"*64
        })
        assert stale.status_code == 409
        assert lease(client, server, secret) is None
        client.post(f"/api/jobs/{jid}/videos/15/download", headers=auth).raise_for_status()
        download = eventually(lambda: lease(client, server, secret))
        client.post(f"/api/workers/{server}/complete", headers=secret, json={
            "ticket_id": download["ticket_id"], "epoch": download["epoch"], "status": "completed",
            "bytes": 10, "sha256": "a"*64
        }).raise_for_status()
        row = next(row for row in client.get("/api/videos", headers=auth).json() if row["job_id"] == jid)
        assert row["status"] == "completed" and row["host"] == "Проверка каталога"


def test_live_numeric_metadata_saved(monkeypatch):
    if os.getenv("KFARM_TEST_LIVE") != "1":
        pytest.skip("opt-in live Kinescope check")
    migrate()
    account = user()
    server, secret = worker(account[0], "Live")
    monkeypatch.setenv("KINESCOPE_OWNER", account[1])
    monkeypatch.setenv("KFARM_PUBLIC_ID_SCOPE", "200810246:200810246")
    with TestClient(app, client=("live-numeric", 55550)) as client:
        _, auth = login(client, account, "live-numeric")
        client.post("/api/workers/register", params={"worker_id": server}, headers=secret,
                    json={**metrics(), "version": "3"}).raise_for_status()
        jid = create(client, auth, [server], "[200810246,200810246]", mode="scan")
        work = eventually(lambda: lease(client, server, secret))
        reply = client.post(f"/api/workers/{server}/kinescope/check", headers=secret, json={
            "ticket_id": work["ticket_id"], "epoch": work["epoch"], "external_id": 200810246
        })
        assert reply.json()["state"] == "done"
        row = next(row for row in client.get("/api/videos", headers=auth).json() if row["job_id"] == jid)
        assert row["external_id"] == "200810246" and row["data"]["title"] and row["status"] == "found"


def test_registration_creates_isolated_operator():
    username = "signup-" + uuid4().hex[:12]
    password = "synthetic-test-password-2026"
    with TestClient(app, client=(username, 55550)) as client:
        assert client.get("/api/registration").json() == {"enabled": True}
        response = client.post("/api/registration", json={"username": username.upper(), "password": password})
        assert response.status_code == 201 and response.json() == {"username": username}
        session = client.post("/api/login", json={"username": username, "password": password}).json()
        assert session["role"] == "operator"
        auth = headers(session["token"])
        assert client.get("/api/workers", headers=auth).json() == []
        assert client.get("/api/videos", headers=auth).json() == []
