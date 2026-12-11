"""Integration with the authenticated Kinescope Video v1 API."""

import json
import re
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx

from .domain import MAX_ID, MIMES, hls_resource_url, media_url, retry_after

API = "https://api.kinescope.io"


class Kinescope:
    def __init__(self, owner, token_path, mapping_path, project):
        self.owner = owner
        self.project = str(UUID(project))
        self.token = Path(token_path).read_text().strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{8,512}", self.token):
            raise ValueError("Invalid Kinescope token format")
        raw = json.loads(Path(mapping_path).read_text())
        if not isinstance(raw, dict):
            raise ValueError("Kinescope ID map must be an object")
        self.ids = {}
        self.hls = {}
        for key, value in raw.items():
            if not re.fullmatch(r"0|[1-9][0-9]{0,18}", key) or int(key) > MAX_ID:
                raise ValueError("Invalid numeric Kinescope map key")
            if isinstance(value, dict):
                if set(value) != {"video_id", "hls_url"}:
                    raise ValueError("Invalid Kinescope HLS mapping")
                video_id = str(UUID(value["video_id"]))
                manifest = hls_resource_url(value["hls_url"])
                if not manifest or urlsplit(manifest).hostname != "kinescope.io" or (
                    urlsplit(manifest).path != f"/{video_id}/master.m3u8"
                ):
                    raise ValueError("Kinescope HLS manifest must match the configured video UUID")
                self.hls[int(key)] = manifest
                self.ids[int(key)] = video_id
            else:
                self.ids[int(key)] = str(UUID(value))
        self.client = httpx.Client(base_url=API, follow_redirects=False, trust_env=False,
                                   headers={"Accept": "application/json", "Accept-Encoding": "identity"})

    def contains(self, video):
        return video in self.ids

    def allows_account(self, username):
        return username == self.owner

    def inspect(self, video, timeout, *, account=None):
        if account is not None and not self.allows_account(account):
            return {"status": "forbidden"}, None
        expected = self.ids.get(video)
        if not expected:
            return {"status": "not_found"}, None
        deadline = time.monotonic() + timeout
        try:
            with self.client.stream("GET", f"/v1/videos/{expected}", timeout=timeout,
                                    headers={"Authorization": f"Bearer {self.token}"}) as response:
                code = response.status_code
                report = {"http_status": code, "status": "failed"}
                if code in {401, 403, 451}:
                    return {**report, "status": "forbidden"}, None
                if code == 404:
                    return {**report, "status": "not_found"}, None
                if code == 429 or code >= 500 or code == 408:
                    return {**report, "status": "rate_limited" if code == 429 else "upstream",
                            "retry_after": retry_after(response.headers.get("Retry-After", ""))}, None
                if code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                    return report, None
                blob = bytearray()
                for part in response.iter_raw(chunk_size=8192):
                    if time.monotonic() > deadline:
                        return {"status": "timeout"}, None
                    blob.extend(part)
                    if len(blob) > 1024**2:
                        return report, None
                data = json.loads(blob)["data"]
            if str(UUID(data["id"])) != expected or str(UUID(data["project_id"])) != self.project:
                return {**report, "status": "forbidden"}, None
            if data.get("status") != "done":
                return report, None
            title = data["title"]
            if not isinstance(title, str):
                return report, None
            metadata = {"title": title.strip()[:250] or expected, "download_allowed": False,
                        "provider_video_id": expected, "source_url": f"https://kinescope.io/{expected}"}
            report.update(status="found", metadata=metadata)
            manifest = self.hls.get(video)
            if manifest:
                # The authenticated project must also grant a download for this video.
                if any(isinstance(asset, dict) and asset.get("video_id") == expected
                       and media_url(asset.get("download_link")) for asset in (data.get("assets") or [])):
                    identity = uuid5(NAMESPACE_URL, f"kinescope-hls:{expected}:{data.get('version')}")
                    metadata.update(download_allowed=True, delivery="hls", mime="video/mp4",
                                    provider_asset_id=str(identity))
                    return report, manifest
                return report, None
            asset, link = self.select_asset(data["assets"], expected)
            if asset:
                metadata.update(asset, download_allowed=True)
            return report, link
        except httpx.TimeoutException:
            return {"status": "timeout"}, None
        except httpx.RequestError:
            return {"status": "network"}, None
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return {"status": "failed"}, None

    @staticmethod
    def select_asset(assets, expected):
        mimes = {extension: mime for mime, extension in MIMES.items()}
        for asset in sorted((row for row in assets if isinstance(row, dict)),
                            key=lambda item: item.get("quality") != "original"):
            link = media_url(asset.get("download_link"))
            mime = mimes.get(str(asset.get("filetype", "")).lower())
            size, md5 = asset.get("file_size"), asset.get("md5")
            if not (link and mime and type(size) is int and 0 < size <= 2**50
                    and isinstance(md5, str) and re.fullmatch(r"[a-fA-F0-9]{32}", md5)):
                continue
            try:
                if str(UUID(asset["video_id"])) != expected:
                    continue
                asset_id = str(UUID(asset["id"]))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            return {"mime": mime, "bytes": size, "provider_md5": md5.lower(), "provider_asset_id": asset_id}, link
        return None, None
