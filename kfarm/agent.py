import concurrent.futures
import errno
import fcntl
import json
import logging
import os
import re
import shutil
import signal
import ssl
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import md5, sha256
from pathlib import Path
from uuid import UUID

import httpx
import psutil
from pydantic import ValidationError

from .domain import HEARTBEAT_SECONDS, VERSION, media_url, origin, file_path
from .hls import HLSDownload, HLSError
from .models import Metadata

LOG = logging.getLogger("agent")
CHUNK_BYTES = 256 * 1024


class Cancelled(Exception):
    pass


class TransferError(Exception):
    def __init__(self, status, retry_after=0, http_status=None):
        self.status = status
        self.retry_after = retry_after
        self.http_status = http_status


def retry_after(value):
    try:
        try:
            seconds = int(value)
        except ValueError:
            seconds = int((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()) + 1
        return min(2147483647, max(0, seconds))
    except (TypeError, ValueError, OverflowError):
        return 0


def response_error(response):
    code = response.status_code
    if code in {401, 403, 451}:
        raise TransferError("forbidden", http_status=code)
    if code == 429:
        raise TransferError("rate_limited", retry_after(response.headers.get("Retry-After", "")), code)
    if code >= 500 or code == 408:
        raise TransferError("upstream", retry_after(response.headers.get("Retry-After", "")), code)


def ram_available():
    available = psutil.virtual_memory().available
    group = Path("/sys/fs/cgroup")
    try:
        relative = next(line.split("::", 1)[1] for line in Path("/proc/self/cgroup").read_text().splitlines()
                        if line.startswith("0::")).lstrip("/")
        current = group / relative
        if not current.is_relative_to(group) or ".." in current.parts:
            current = group
        for directory in (current, *[path for path in current.parents if path.is_relative_to(group)]):
            cap = (directory / "memory.max").read_text().strip()
            if cap != "max":
                available = min(available, max(0, int(cap) - int((directory / "memory.current").read_text())))
    except (OSError, ValueError, StopIteration):
        pass
    return available


def metrics(root, inflight):
    disk, memory = shutil.disk_usage(root), psutil.virtual_memory()
    io, net = psutil.disk_io_counters(), psutil.net_io_counters()
    process = psutil.Process()
    return {
        "version": VERSION, "cpu": psutil.cpu_percent(), "ram_percent": memory.percent,
        "ram_free": ram_available(), "ram_total": memory.total, "swap_used": psutil.swap_memory().used,
        "disk_free": disk.free, "disk_total": disk.total,
        "net_rx": net.bytes_recv if net else 0, "net_tx": net.bytes_sent if net else 0,
        "disk_read": io.read_bytes if io else 0, "disk_write": io.write_bytes if io else 0,
        "load": os.getloadavg()[0], "open_files": process.num_fds(),
        "active_connections": len(process.net_connections(kind="inet")),
        "uptime": int(time.time() - process.create_time()), "inflight": inflight,
    }


def check_signal(cancel):
    if cancel.is_set():
        raise Cancelled


def safe_directory(root, target):
    directory = root
    for part in target.parts:
        directory /= part
        directory.mkdir(mode=0o750, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise TransferError("failed")
    return directory


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_metadata(directory, metadata):
    tmp = directory / "metadata.json.part"
    with securely_open(tmp, "w") as stream:
        json.dump(metadata, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(directory / "metadata.json")


def securely_open(path, mode):
    return open(path, mode, opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, 0o640))


def hashes(path, cancel, check_md5=False):
    sha = sha256()
    provider = md5(usedforsecurity=False) if check_md5 else None
    with securely_open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_BYTES), b""):
            check_signal(cancel)
            sha.update(chunk)
            if provider:
                provider.update(chunk)
    return sha.hexdigest(), provider.hexdigest() if provider else None


def verify_file(path, metadata, cancel):
    if not path.is_file() or path.stat().st_size != metadata["bytes"]:
        return None
    expected_sha, expected_md5 = metadata.get("sha256"), metadata.get("provider_md5")
    if not expected_sha and not expected_md5:
        return None
    actual_sha, actual_md5 = hashes(path, cancel, check_md5=bool(expected_md5))
    if (expected_sha and expected_sha != actual_sha) or (expected_md5 and expected_md5 != actual_md5):
        return None
    return actual_sha, actual_md5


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

    def inspect(self, video, timeout, cancel):
        start = time.monotonic()
        result = {"external_id": video, "status": "failed"}
        try:
            with self.source.stream("GET", f"/catalog/{video}", timeout=timeout) as response:
                result["http_status"] = response.status_code
                response_error(response)
                if response.status_code in {404, 410}:
                    result["status"] = "not_found"
                elif response.status_code == 200 and response.headers.get("Content-Type", "").split(";")[0] == "application/json":
                    if response.headers.get("Content-Encoding", "identity") != "identity":
                        raise TransferError("skipped")
                    blob = bytearray()
                    for value in response.iter_raw(chunk_size=8192):
                        check_signal(cancel)
                        blob.extend(value)
                        if len(blob) > 32768 or time.monotonic() - start > timeout:
                            raise TransferError("skipped")
                    data = json.loads(blob)
                    if not isinstance(data, dict) or type(data.get("video_id")) is not int or data.pop("video_id") != video:
                        raise TransferError("skipped")
                    metadata = Metadata.model_validate(data)
                    metadata.source_url = None
                    metadata.download_url = None
                    result.update(status="found", metadata=metadata.model_dump())
                elif 200 <= response.status_code < 400:
                    result["status"] = "skipped"
        except TransferError as error:
            result.update(status=error.status, retry_after=error.retry_after)
        except httpx.TimeoutException:
            result["status"] = "timeout"
        except httpx.RequestError:
            result["status"] = "network"
        except (ValidationError, ValueError, AttributeError):
            result["status"] = "skipped"
        result["duration_ms"] = min(1200000, round((time.monotonic() - start) * 1000))
        return result

    def transfer(self, work, lease, cancel, path):
        metadata = work["metadata"]
        expected = metadata["bytes"]
        size = path.stat().st_size if path.is_file() else 0
        if size > expected or (size == expected and not verify_file(path, metadata, cancel)):
            path.unlink()
            size = 0
        if size == expected:
            return
        if ram_available() < self.min_ram:
            raise TransferError("memory")
        if shutil.disk_usage(path.parent).free < self.min_disk + expected - size:
            raise TransferError("disk")
        url = f"/media/{work['video_id']}"
        provider = work.get("source") == "kinescope"
        if provider:
            link = self.kinescope("link", lease, cancel, work["timeout"])
            if link["status"] != "authorized":
                raise TransferError(link["status"], link.get("retry_after", 0), link.get("http_status"))
            url = media_url(link.get("url"))
            if not url:
                raise TransferError("integrity")
        self.permit(lease, cancel)
        headers = {"Range": f"bytes={size}-"} if size else {}
        with self.source.stream("GET", url, headers=headers, timeout=work["timeout"]) as response:
            response_error(response)
            if response.status_code == 200:
                size = 0
            elif response.status_code == 206 and size:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if not match or tuple(map(int, match.groups())) != (size, expected - 1, expected):
                    raise TransferError("integrity")
            elif response.status_code == 416 and size:
                path.unlink(missing_ok=True)
                raise TransferError("interrupted")
            else:
                raise TransferError("failed")
            allowed_mimes = {metadata["mime"]}
            if provider:
                allowed_mimes.add("application/octet-stream")
            if response.headers.get("content-type", "").split(";")[0].strip().lower() not in allowed_mimes or (
                    response.headers.get("content-encoding", "identity").lower() != "identity"):
                raise TransferError("integrity")
            raw_length = response.headers.get("content-length")
            if raw_length is not None and (not raw_length.isdecimal() or int(raw_length) != expected - size):
                raise TransferError("integrity")
            if shutil.disk_usage(path.parent).free < self.min_disk + expected - size:
                raise TransferError("disk")
            last_report = time.monotonic()
            with securely_open(path, "ab" if size else "wb") as stream:
                for chunk in response.iter_raw(chunk_size=CHUNK_BYTES):
                    check_signal(cancel)
                    if ram_available() < self.min_ram:
                        raise TransferError("memory")
                    if shutil.disk_usage(path.parent).free < self.min_disk + len(chunk):
                        raise TransferError("disk")
                    size += len(chunk)
                    if size > expected:
                        raise TransferError("integrity")
                    stream.write(chunk)
                    if time.monotonic() - last_report >= 2:
                        self.send(f"{self.prefix}/file-progress", {**lease, "bytes": size}, cancel)
                        last_report = time.monotonic()
                stream.flush()
                os.fsync(stream.fileno())
        if size != expected:
            raise TransferError("interrupted", http_status=response.status_code)
        return response.status_code

    def transfer_hls(self, work, lease, cancel, path):
        def resources(extra_disk):
            check_signal(cancel)
            if ram_available() < self.min_ram:
                raise TransferError("memory")
            if shutil.disk_usage(path.parent).free < self.min_disk + extra_disk:
                raise TransferError("disk")

        def progress(size):
            self.send(f"{self.prefix}/file-progress", {**lease, "bytes": size}, cancel)

        resources(0)
        link = self.kinescope("link", lease, cancel, work["timeout"])
        if link["status"] != "authorized":
            raise TransferError(link["status"], link.get("retry_after", 0), link.get("http_status"))
        downloader = HLSDownload(self.source, work["timeout"], lambda: self.permit(lease, cancel),
                                 resources, progress, response_error)
        return downloader.download(link.get("url"), path, on_phase=lambda phase, size: self.send(
            f"{self.prefix}/file-progress", {**lease, "bytes": size, "phase": phase}, cancel))

    def verify_hls_cache(self, final, metadata, cancel):
        try:
            with securely_open(final.parent / "metadata.json", "r") as stream:
                saved = json.loads(stream.read(16384))
            size = saved.get("bytes")
            sha = saved.get("sha256")
            if (saved.get("provider_asset_id") == metadata["provider_asset_id"] and type(size) is int
                    and isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{64}", sha)):
                return verify_file(final, {"bytes": size, "sha256": sha}, cancel)
        except (OSError, ValueError, AttributeError):
            pass
        return None

    def download(self, work, lease, cancel):
        metadata = work["metadata"]
        file = file_path(work["video_id"], metadata)
        directory = safe_directory(self.root, file.parent)
        final = directory / file.name
        partial = final.with_suffix(final.suffix + ".part")
        lock = securely_open(directory / ".lock", "a")
        report = {"status": "failed"}
        try:
            while not cancel.is_set():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    cancel.wait(0.25)
            check_signal(cancel)
            http_status = None
            hls = metadata.get("delivery") == "hls"
            if hls:
                verified = self.verify_hls_cache(final, metadata, cancel)
            else:
                verified = verify_file(final, metadata, cancel)
            if not verified:
                if hls:
                    http_status = self.transfer_hls(work, lease, cancel, partial)
                    with securely_open(partial, "rb") as stream:
                        os.fsync(stream.fileno())
                    verified = hashes(partial, cancel)
                else:
                    http_status = self.transfer(work, lease, cancel, partial)
                    verified = verify_file(partial, metadata, cancel)
                if not verified:
                    partial.unlink()
                    raise TransferError("interrupted")
                # Revalidate the lease before promoting a verified partial file.
                self.send(f"{self.prefix}/file-progress", {**lease, "bytes": partial.stat().st_size}, cancel)
                check_signal(cancel)
                partial.replace(final)
            size = final.stat().st_size
            write_metadata(directory, {**metadata, "video_id": work["video_id"], "bytes": size, "sha256": verified[0]})
            sync_directory(directory)
            report = {"status": "completed", "bytes": size, "sha256": verified[0],
                      "provider_md5": verified[1], "http_status": http_status}
            self.send(f"{self.prefix}/complete", {**lease, **report}, cancel)
            return
        except HLSError as error:
            report = {"status": error.status}
        except TransferError as error:
            report = {"status": error.status, "retry_after": error.retry_after, "http_status": error.http_status}
            if error.status == "integrity":
                partial.unlink(missing_ok=True)
        except MemoryError:
            report = {"status": "memory"}
        except httpx.TimeoutException:
            report = {"status": "timeout"}
        except httpx.RequestError:
            report = {"status": "network"}
        except OSError as error:
            report = {"status": "disk" if error.errno in {errno.ENOSPC, errno.EDQUOT}
                      else "memory" if error.errno == errno.ENOMEM else "failed"}
        finally:
            lock.close()
        self.send(f"{self.prefix}/fail", {**lease, **report}, cancel)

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
                        report = self.inspect(video, work["timeout"], cancel)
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


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = json.loads(Path(os.environ["KFARM_AGENT_CONFIG"]).read_text())
    lab = os.getenv("KFARM_LAB") == "1"
    public = origin(settings["public"], allow_http=lab or settings.get("allow_http") is True)
    agent = Agent(settings["worker_id"], settings["token"], public,
                  origin(settings["catalog"], lab), Path(settings["storage"]), settings.get("threads", 16),
                  settings.get("ca") or None)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: agent.stop.set())
    agent.run()


if __name__ == "__main__":
    main()
