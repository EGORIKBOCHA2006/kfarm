"""Download a leased video and report the verified result."""

import errno
import fcntl
import json
import os
import re
import shutil
import time

import httpx

from ...domain import file_path, media_url
from ..metrics import ram_available
from ..transfer import TransferError, check_signal, response_error
from .hls import HLSDownload, HLSError
from .storage import (
    CHUNK_BYTES, hashes, safe_directory, securely_open, sync_directory, verify_file, write_metadata,
)


class DownloadTask:
    def __init__(self, *, source, root, limits, work, cancel, permit, get_link, report):
        self.source = source
        self.root = root
        self.limits = limits
        self.work = work
        self.cancel = cancel
        self.permit = permit
        self.get_link = get_link
        self.report = report

    def check_resources(self, directory, extra_disk):
        min_disk, min_ram = self.limits()
        if ram_available() < min_ram:
            raise TransferError("memory")
        self.check_disk(directory, min_disk, extra_disk)

    @staticmethod
    def check_disk(directory, min_disk, extra_disk):
        if shutil.disk_usage(directory).free < min_disk + extra_disk:
            raise TransferError("disk")

    def transfer_file(self, path):
        work, cancel = self.work, self.cancel
        metadata = work["metadata"]
        expected = metadata["bytes"]
        size = path.stat().st_size if path.is_file() else 0
        if size > expected or (size == expected and not verify_file(path, metadata, cancel)):
            path.unlink()
            size = 0
        if size == expected:
            return
        self.check_resources(path.parent, expected - size)
        url = f"/media/{work['video_id']}"
        provider = work.get("source") == "kinescope"
        if provider:
            link = self.get_link()
            if link["status"] != "authorized":
                raise TransferError(link["status"], link.get("retry_after", 0), link.get("http_status"))
            url = media_url(link.get("url"))
            if not url:
                raise TransferError("integrity")
        self.permit()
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
            self.check_disk(path.parent, self.limits()[0], expected - size)
            last_report = time.monotonic()
            with securely_open(path, "ab" if size else "wb") as stream:
                for chunk in response.iter_raw(chunk_size=CHUNK_BYTES):
                    check_signal(cancel)
                    self.check_resources(path.parent, len(chunk))
                    size += len(chunk)
                    if size > expected:
                        raise TransferError("integrity")
                    stream.write(chunk)
                    if time.monotonic() - last_report >= 2:
                        self.report("file-progress", {"bytes": size})
                        last_report = time.monotonic()
                stream.flush()
                os.fsync(stream.fileno())
        if size != expected:
            raise TransferError("interrupted", http_status=response.status_code)
        return response.status_code

    def transfer_hls(self, path):
        work, cancel = self.work, self.cancel
        def resources(extra_disk):
            check_signal(cancel)
            self.check_resources(path.parent, extra_disk)

        def progress(size):
            self.report("file-progress", {"bytes": size})

        resources(0)
        link = self.get_link()
        if link["status"] != "authorized":
            raise TransferError(link["status"], link.get("retry_after", 0), link.get("http_status"))
        downloader = HLSDownload(self.source, work["timeout"], self.permit,
                                 resources, progress, response_error)
        return downloader.download(link.get("url"), path, on_phase=lambda phase, size: self.report(
            "file-progress", {"bytes": size, "phase": phase}))

    def verify_hls_cache(self, final):
        metadata, cancel = self.work["metadata"], self.cancel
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

    def run(self):
        work, cancel = self.work, self.cancel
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
                verified = self.verify_hls_cache(final)
            else:
                verified = verify_file(final, metadata, cancel)
            if not verified:
                if hls:
                    http_status = self.transfer_hls(partial)
                    with securely_open(partial, "rb") as stream:
                        os.fsync(stream.fileno())
                    verified = hashes(partial, cancel)
                else:
                    http_status = self.transfer_file(partial)
                    verified = verify_file(partial, metadata, cancel)
                if not verified:
                    partial.unlink()
                    raise TransferError("interrupted")
                # Revalidate the lease before promoting a verified partial file.
                self.report("file-progress", {"bytes": partial.stat().st_size})
                check_signal(cancel)
                partial.replace(final)
            size = final.stat().st_size
            write_metadata(directory, {**metadata, "video_id": work["video_id"], "bytes": size, "sha256": verified[0]})
            sync_directory(directory)
            report = {"status": "completed", "bytes": size, "sha256": verified[0],
                      "provider_md5": verified[1], "http_status": http_status}
            self.report("complete", report)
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
        self.report("fail", report)
