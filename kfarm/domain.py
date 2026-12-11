import os
import re
import secrets
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from pathlib import PurePosixPath
from random import uniform
from urllib.parse import urlsplit
from uuid import UUID

MAX_ID = 2**63 - 2
LEASE_SECONDS = int(os.getenv("LEASE_SECONDS", "30"))
HEARTBEAT_SECONDS = int(os.getenv("HEARTBEAT_SECONDS", "5"))
VERSION = "3"
TRANSITIONS = {
    "start": {"created": "running"},
    "pause": {"running": "pausing"},
    "resume": {"pausing": "running", "paused": "running"},
    "stop": {"created": "stopped", "running": "stopped", "paused": "stopped", "pausing": "stopped"},
}
MIMES = {"video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov", "video/mp2t": "ts"}


def parse_range(value):
    value = value.strip()
    if not value:
        return 0, None
    if re.fullmatch(r"[0-9]{1,19}", value):
        start, end = 0, int(value)
    else:
        match = re.fullmatch(r"\[\s*([0-9]{1,19})\s*,\s*([0-9]{1,19})?\s*\]", value)
        if not match:
            raise ValueError("Ожидается A, [A,B] или [A,]")
        start, end = int(match[1]), int(match[2]) if match[2] else None
    if start > MAX_ID or (end is not None and not start <= end <= MAX_ID):
        raise ValueError("Некорректные границы диапазона")
    return start, end


def block_end(start, end, size):
    return min(MAX_ID if end is None else end, start + size - 1)


def relative_file(external_id, mime):
    number = str(external_id)
    return PurePosixPath(number[:3], number, "video." + MIMES[mime])


def file_path(external_id, metadata):
    if metadata.get("provider_asset_id"):
        return PurePosixPath("kinescope", str(UUID(metadata["provider_video_id"])),
                             str(UUID(metadata["provider_asset_id"])), "video." + MIMES[metadata["mime"]])
    return relative_file(external_id, metadata["mime"])


def storage_root(path):
    if not re.fullmatch(r"/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*(?:/|$)){2,}", path):
        raise ValueError("Укажите отдельный абсолютный каталог, например /srv/kfarm")
    return str(PurePosixPath(path))


def retry_after(value):
    try:
        try:
            seconds = int(value)
        except ValueError:
            seconds = int((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()) + 1
        return min(2147483647, max(0, seconds))
    except (TypeError, ValueError, OverflowError):
        return 0


def retry_delay(attempt, retry_after=0):
    return max(retry_after, min(300, 2 ** min(attempt, 9)) + uniform(0, 1))


def progress(total, checked, rate):
    return {
        "percent": round(100 * min(checked, total) / total, 2) if total else None,
        "eta": round(max(total - checked, 0) / rate) if total and rate > 0 else None,
    }


def utcnow():
    return datetime.now(timezone.utc)


def token():
    return secrets.token_urlsafe(32)


def digest(value):
    return sha256(value.encode()).hexdigest()


def origin(value, allow_http=False):
    parsed = urlsplit(value)
    schemes = {"https", "http"} if allow_http else {"https"}
    if (parsed.scheme not in schemes or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment):
        raise ValueError("Ожидается доверенный origin HTTPS")
    return value.rstrip("/")


MEDIA_HOSTS = {"s3.kinescope.io", "kinescopecdn.net"}


def media_url(value):
    if not isinstance(value, str) or not value.isascii() or not 1 <= len(value) <= 8192:
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" and parts.hostname in MEDIA_HOSTS and parts.port in {443, None}
                and parts.username is None and parts.password is None and parts.path.startswith("/")
                and not parts.fragment and not re.search(r"[\s\\]", value)):
            return value
    except ValueError:
        pass
    return None



def hls_resource_url(value):
    """Allow only public HTTPS hosts operated by the configured source."""
    if not isinstance(value, str) or not value.isascii() or not 1 <= len(value) <= 8192:
        return None
    try:
        parts = urlsplit(value)
        hostname = parts.hostname or ""
        if (parts.scheme == "https" and parts.port in {443, None} and parts.username is None
                and parts.password is None and not parts.fragment and parts.path.startswith("/")
                and (hostname in {"kinescope.io", "s3.kinescope.io", "kinescopecdn.net"}
                     or hostname.endswith(".kinescopecdn.net"))
                and not re.search(r"[\s\\]", value)):
            return value
    except ValueError:
        pass
    return None
