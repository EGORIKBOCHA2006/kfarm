import os
import subprocess
import sys
import time
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from kfarm.db import connect, migrate
from kfarm.domain import digest, token

from test_integration import create, eventually, headers, user

pytestmark = pytest.mark.skipif(os.getenv("KFARM_TEST_SYSTEM") != "1", reason="requires PostgreSQL, RabbitMQ and loopback")


def launch(bundle, args, **env):
    output = (bundle / (str(uuid4()) + ".log")).open("wb")
    try:
        process = subprocess.Popen([sys.executable, "-m", *args], env={**os.environ, **env},
                                   stdout=output, stderr=subprocess.STDOUT)
    finally:
        output.close()
    return process


def launch_api(bundle, spec, port, **env):
    return launch(bundle, ["uvicorn", "--app-dir", str(Path(__file__).parent / "fixtures"), spec, "--host", "127.0.0.1", "--port", str(port),
                           "--no-access-log"], **env)


def healthy(base):
    try:
        return httpx.get(base + "/health", timeout=1, trust_env=False).status_code == 200
    except httpx.RequestError:
        return False


def stop(process, force=False):
    if process.poll() is None:
        process.kill() if force else process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def add_agent(owner, tmp, ordinal, threads, public, catalog):
    import json

    name, wid, secret = f"agent-{ordinal}", uuid4(), token()
    root = tmp / name
    root.mkdir(exist_ok=True)
    path = tmp / f"{name}.json"
    path.touch(mode=0o600)
    config = {"token": secret, "worker_id": str(wid), "storage": str(root), "threads": threads,
              "public": public, "catalog": catalog}
    path.write_text(json.dumps(config))
    with connect() as db:
        db.execute("""INSERT INTO workers(id,owner,name,storage_path,min_disk_bytes,min_ram_bytes,threads,request_rps,token_hash)
                      VALUES (%s,%s,%s,%s,10000000,16000000,%s,250,%s)""",
                   [wid, owner, name, str(root), threads, digest(secret)])
    return str(wid), path


@pytest.fixture
def rig(tmp_path):
    migrate()
    public = os.environ.get("PUBLIC_ORIGIN", "http://127.0.0.1:58122")
    catalog = os.environ.get("CATALOG_ORIGIN", "http://127.0.0.1:58123")
    port, mock_port = (int(url.rsplit(":", 1)[-1]) for url in (public, catalog))
    processes = []

    def node(args, **env):
        process = launch(tmp_path, args, **env)
        processes.append(process)
        return process

    def serve(spec, port, **env):
        process = launch_api(tmp_path, spec, port, **env)
        processes.append(process)
        return process

    try:
        yield tmp_path, (public, catalog, port, mock_port), node, serve
    finally:
        for process in reversed(processes):
            stop(process)


def test_running_agents_faults_and_resume(rig):
    root, (public, catalog, api_port, mock_port), node, serve = rig
    serve("mock_catalog:app", mock_port, MOCK_DELAY="0.10")
    coordinator = serve("kfarm.api:app", api_port)
    eventually(lambda: healthy(public))
    eventually(lambda: healthy(catalog))
    owner, username, password = user()
    agents = [add_agent(owner, root, index + 1, index + 1, public, catalog) for index in range(3)]
    with httpx.Client(base_url=public, timeout=10, trust_env=False) as client:
        auth = headers(client.post("/api/login", json={"username": username, "password": password}).json()["token"])
        ids = [wid for wid, _ in agents]
        first = node(["kfarm.worker"], KFARM_AGENT_CONFIG=str(agents[0][1]))
        eventually(lambda: sum(x["online"] for x in client.get("/api/workers", headers=auth).json() if x["id"] in ids) == 1)
        jid = create(client, auth, ids, "[1,75]", block_size=8, retries=4, timeout=6)
        eventually(lambda: client.get(f"/api/jobs/{jid}", headers=auth).json()["active_threads"] > 0)
        # Let the first rate-limit response reach PostgreSQL before killing the process.
        eventually(lambda: client.get(f"/api/jobs/{jid}", headers=auth).json()["http_statuses"].get("429", 0))
        eventually(lambda: any(
            item["kind"] == "scan"
            for item in client.get(f"/api/workers/{ids[0]}", headers=auth).json()["active"]
        ))
        stop(first, force=True)
        for _, config in agents[1:]:
            node(["kfarm.worker"], KFARM_AGENT_CONFIG=str(config))
        before = client.get(f"/api/jobs/{jid}", headers=auth).json()["checked"]
        assert before > 0
        stop(coordinator, force=True)
        coordinator = serve("kfarm.api:app", api_port)
        eventually(lambda: healthy(public))
        assert client.get(f"/api/jobs/{jid}", headers=auth).json()["checked"] >= before
        # The returned block should be leased by a remaining agent as the dead heartbeat expires.
        def failed_over():
            rows = client.get(f"/api/jobs/{jid}/events", headers=auth).json()
            expired = {row["block_id"] for row in rows if row["code"] == "lease_expired"}
            return any(row["operation"] == "lease" and row["block_id"] in expired and row["worker_id"] != ids[0] for row in rows)
        eventually(failed_over, seconds=35)
        node(["kfarm.worker"], KFARM_AGENT_CONFIG=str(agents[0][1]))
        eventually(lambda: {x["id"] for x in client.get("/api/workers", headers=auth).json() if x["online"]} >= set(ids))
        eventually(lambda: client.get(f"/api/jobs/{jid}", headers=auth).json()["state"] == "completed", seconds=90)
        job = client.get(f"/api/jobs/{jid}", headers=auth).json()
        rows = client.get(f"/api/jobs/{jid}/items", headers=auth).json()
        by_id = {int(row["external_id"]): row for row in rows}
        assert len(by_id) == job["checked"] == 75
        assert by_id[2]["status"] == "forbidden"
        assert by_id[8]["status"] == "found"
        assert by_id[7]["status"] == "completed"
        assert job["http_statuses"]["429"] >= 1
        stats = httpx.get(catalog + "/_mock/stats", trust_env=False).json()
        assert stats["range"]["7"] >= 1
        assert "2" not in stats["media"] and "8" not in stats["media"]
        completed = [row for row in rows if row["status"] == "completed"]
        for row in completed:
            file = Path(row["storage_path"])
            assert file.stat().st_size == row["bytes"]
            assert sha256(file.read_bytes()).hexdigest() == row["sha256"]
        assert len(list(root.rglob("video.mp4"))) == len(completed)
        assert client.get(f"/api/jobs/{jid}/export", headers=auth).text.startswith("id,status,title")


def test_at_least_100_simultaneous_catalog_requests(rig):
    root, (public, catalog, api_port, mock_port), node, serve = rig
    serve("mock_catalog:app", mock_port, MOCK_DELAY="19")
    serve("kfarm.api:app", api_port, GLOBAL_RPS="500")
    eventually(lambda: healthy(public))
    owner, username, password = user()
    agents = [add_agent(owner, root, x, 40, public, catalog) for x in range(1, 4)]
    for _, config in agents:
        node(["kfarm.worker"], KFARM_AGENT_CONFIG=str(config))
    with httpx.Client(base_url=public, timeout=15, trust_env=False) as client:
        auth = headers(client.post("/api/login", json={"username": username, "password": password}).json()["token"])
        eventually(lambda: {x["id"] for x in client.get("/api/workers", headers=auth).json() if x["online"]} >= {wid for wid, _ in agents})
        start = time.monotonic()
        jid = create(client, auth, [wid for wid, _ in agents], "[10000,10119]", scan_rps=250, timeout=28)
        result = eventually(lambda: (job if (job := client.get(f"/api/jobs/{jid}", headers=auth).json())["state"] == "completed"
                                     else None), seconds=75)
        elapsed = time.monotonic() - start
        peak = httpx.get(catalog + "/_mock/stats", trust_env=False).json()["peak"]
        print(f"load: requests=120 agents=3 worker_slots=120 peak_catalog={peak} elapsed_seconds={elapsed:.2f}", flush=True)
        assert result["checked"] == 120
        assert peak >= 100
