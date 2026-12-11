"""Worker lifecycle, coordinator protocol and lease execution."""

import concurrent.futures
import errno
import logging
import ssl
import threading
import time
from uuid import UUID

import httpx

from ..domain import HEARTBEAT_SECONDS
from .downloads.task import DownloadTask
from .metrics import metrics
from .tasks.scan import inspect_video
from .transfer import Cancelled, TransferError

LOG = logging.getLogger("agent")


class Agent:
    def __init__(self, worker, secret, public, catalog, root, threads, ca=None):
        self.worker = str(UUID(worker))
        self.prefix = f"/api/workers/{self.worker}"
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("storage directory required")
        self.threads = threads
        self.public = public
        self.catalog = catalog
        tls = ssl.create_default_context()
        if ca:
            tls.load_verify_locations(cafile=ca)
        self.client = httpx.Client(base_url=public, headers={"Authorization": f"Bearer {secret}"},
                                   verify=tls, trust_env=False, timeout=6)
        self.source = httpx.Client(base_url=catalog, follow_redirects=False, verify=tls, trust_env=False,
                                   headers={"Accept-Encoding": "identity"},
                                   limits=httpx.Limits(max_connections=threads))
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.inflight = {}
        self.last_heartbeat = 0.0
        self.heartbeat_period = HEARTBEAT_SECONDS
        self.lease_seconds = 30
        self.min_disk = 0
        self.min_ram = 0

    def send(self, path, body=None, cancel=None, timeout=6):
        while not self.stop.is_set() and (cancel is None or not cancel.is_set()):
            try:
                response = self.client.post(path, json=body, timeout=timeout)
                if response.status_code == 409:
                    raise Cancelled
                if response.status_code == 401:
                    self.stop.set()
                    raise Cancelled
                if response.status_code < 500:
                    response.raise_for_status()
                    return response.json() if response.content else None
            except httpx.RequestError:
                pass
            if cancel is None:
                break
            cancel.wait(0.5)
        raise Cancelled

    def heartbeat(self):
        registered = False
        while not self.stop.is_set():
            try:
                with self.lock:
                    snapshot = self.inflight.copy()
                report = metrics(self.root, len(snapshot))
                if not registered:
                    response = self.send(f"/api/workers/register?worker_id={self.worker}", report)
                    registered = True
                else:
                    response = self.send(f"{self.prefix}/heartbeat", report)
                self.last_heartbeat = time.monotonic()
                if "active" not in response:
                    LOG.info("worker registered id=%s", self.worker)
                self.heartbeat_period = response["heartbeat"]
                self.lease_seconds = response["lease_seconds"]
                self.min_disk, self.min_ram = response["min_disk"], response["min_ram"]
                if "active" in response:
                    accepted = {(row["ticket_id"], row["epoch"]) for row in response["active"]}
                    for key in snapshot.keys() - accepted:
                        snapshot[key].set()
            except (Cancelled, httpx.HTTPError, OSError):
                if time.monotonic() - self.last_heartbeat >= self.lease_seconds:
                    with self.lock:
                        for cancel in self.inflight.values():
                            cancel.set()
            self.stop.wait(self.heartbeat_period)

    def permit(self, lease, cancel):
        while True:
            result = self.send(f"{self.prefix}/permit", lease, cancel)
            if result["wait"] <= 0:
                return
            if cancel.wait(min(1, result["wait"])):
                raise Cancelled

    def kinescope(self, command, data, cancel, timeout):
        path = f"{self.prefix}/kinescope/{command}"
        while True:
            result = self.send(path, data, cancel, timeout=timeout + 10)
            if not result.get("wait"):
                return result
            if cancel.wait(min(1, result["wait"])):
                raise Cancelled

    def download(self, work, lease, cancel):
        def report(operation, status):
            return self.send(f"{self.prefix}/{operation}", {**lease, **status}, cancel)

        task = DownloadTask(
            source=self.source, root=self.root, limits=lambda: (self.min_disk, self.min_ram),
            work=work, cancel=cancel, permit=lambda: self.permit(lease, cancel),
            get_link=lambda: self.kinescope("link", lease, cancel, work["timeout"]),
            report=report,
        )
        task.run()

    def execute(self, work, cancel):
        lease = {"ticket_id": work["ticket_id"], "epoch": work["epoch"]}
        key = lease["ticket_id"], lease["epoch"]
        try:
            if work["kind"] == "scan":
                for video in range(work["next_id"], work["range_end"] + 1):
                    if work.get("source") == "kinescope":
                        state = self.kinescope("check", {**lease, "external_id": video}, cancel, work["timeout"])
                    else:
                        self.permit(lease, cancel)
                        report = inspect_video(self.source, video, work["timeout"], cancel)
                        state = self.send(f"{self.prefix}/progress", {**lease, **report}, cancel)
                    if state["state"] in {"released", "done"}:
                        return
            else:
                self.download(work, lease, cancel)
        except Cancelled:
            pass
        except (MemoryError, OSError, TransferError) as error:
            if work["kind"] == "download" and not self.stop.is_set():
                status = "memory" if isinstance(error, MemoryError) else (
                    error.status if isinstance(error, TransferError) else
                    "disk" if error.errno in {errno.ENOSPC, errno.EDQUOT} else "failed")
                try:
                    self.send(f"{self.prefix}/fail", {**lease, "status": status}, cancel)
                except (Cancelled, httpx.HTTPError):
                    pass
        except Exception as error:
            LOG.warning("agent_operation_error %s", type(error).__name__)
        finally:
            with self.lock:
                self.inflight.pop(key, None)

    def run(self):
        thread = threading.Thread(target=self.heartbeat, daemon=True)
        thread.start()
        with concurrent.futures.ThreadPoolExecutor(self.threads) as pool:
            while not self.stop.is_set():
                with self.lock:
                    free = len(self.inflight) < self.threads
                if not free or time.monotonic() - self.last_heartbeat >= 2 * self.heartbeat_period:
                    self.stop.wait(0.15)
                    continue
                try:
                    work = self.send(f"{self.prefix}/lease")
                    if not work:
                        self.stop.wait(0.25)
                        continue
                    cancel = threading.Event()
                    with self.lock:
                        self.inflight[(work["ticket_id"], work["epoch"])] = cancel
                    LOG.info("lease acquired ticket=%s kind=%s epoch=%s", work["ticket_id"], work["kind"], work["epoch"])
                    pool.submit(self.execute, work, cancel)
                except (Cancelled, httpx.HTTPError):
                    self.stop.wait(0.5)
            with self.lock:
                for cancel in self.inflight.values():
                    cancel.set()
        thread.join(timeout=8)
        self.client.close()
        self.source.close()
