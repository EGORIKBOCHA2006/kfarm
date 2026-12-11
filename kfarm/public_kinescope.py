"""Inspect public structured video metadata in an administrator-authorized range."""
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx

from .domain import MAX_ID, hls_resource_url, retry_after

ORIGIN = "https://kinescope.io"


class VideoPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.json_ld = False
        self.documents = []
        self.downloads = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "script":
            self.json_ld = fields.get("type") == "application/ld+json"
        if tag == "a" and "download" in fields and fields.get("href"):
            self.downloads.append(fields["href"])

    def handle_endtag(self, tag):
        if tag == "script":
            self.json_ld = False

    def handle_data(self, data):
        if self.json_ld:
            try:
                obj = json.loads(data)
            except (ValueError, RecursionError):
                return
            if isinstance(obj, dict) and obj.get("@type") == "VideoObject":
                self.documents.append(obj)


class PublicKinescope:
    def __init__(self, owner, scope=None, allow_public_hls=False):
        self.owner = owner
        self.hls_scope = range(0)
        if allow_public_hls:
            if not scope:
                raise ValueError("KFARM_PUBLIC_HLS requires a configured range of owned videos")
            low, high = map(int, scope.split(":"))
            if not 0 <= low <= high <= MAX_ID or high - low >= 10000:
                raise ValueError("Invalid KFARM_PUBLIC_ID_SCOPE")
            self.hls_scope = range(low, high + 1)
        self.client = httpx.Client(trust_env=False, follow_redirects=False)

    def contains(self, video):
        return 0 <= video <= MAX_ID

    def allows_account(self, username):
        return bool(username)

    def inspect(self, video, timeout, *, account=None):
        if not self.contains(video):
            return {"status": "skipped"}, None
        original = f"{ORIGIN}/{video}"
        url = original
        try:
            for _ in range(4):
                with self.client.stream("GET", url, timeout=timeout,
                                        headers={"Accept-Encoding": "identity"}) as response:
                    code = response.status_code
                    report = {"http_status": code, "status": "failed"}
                    if code in {301, 302, 303, 307, 308} and response.headers.get("location"):
                        url = urljoin(url, response.headers["location"])
                        if not re.fullmatch(r"https://kinescope\.io/[A-Za-z0-9-]{1,64}", url):
                            return {**report, "status": "skipped"}, None
                        continue
                    if code in {401, 403, 451}:
                        return {**report, "status": "forbidden"}, None
                    if code in {404, 410}:
                        return {**report, "status": "not_found"}, None
                    if code == 429 or code >= 500:
                        return {**report, "status": "rate_limited" if code == 429 else "upstream",
                                "retry_after": retry_after(response.headers.get("Retry-After", ""))}, None
                    if code != 200 or "text/html" not in response.headers.get("content-type", ""):
                        return report, None
                    body = bytearray()
                    for part in response.iter_raw(chunk_size=8192):
                        body.extend(part)
                        if len(body) > 1048576:
                            return {**report, "status": "skipped"}, None
                page = VideoPage()
                page.feed(body.decode("utf-8", errors="replace"))
                for item in page.documents:
                    title = item.get("name")
                    if not isinstance(title, str) or not title.strip():
                        continue
                    metadata = {"title": title.strip()[:250], "download_allowed": False, "source_url": original}
                    embed = item.get("embedUrl")
                    match = re.fullmatch(r"https://kinescope\.io/embed/([0-9a-f-]{36})", embed or "") if isinstance(embed, str) else None
                    if match:
                        key = str(UUID(match[1]))
                        metadata["provider_video_id"] = key
                        links = list(page.downloads)
                        if account == self.owner and video in self.hls_scope and isinstance(item.get("contentUrl"), str):
                            links.append(item["contentUrl"])
                        for href in links:
                            link = hls_resource_url(urljoin(url, href))
                            if link and urlsplit(link).path == f"/{key}/master.m3u8":
                                asset = str(uuid5(NAMESPACE_URL, f"kinescope-public-hls:{key}"))
                                metadata.update(download_allowed=True, delivery="hls", mime="video/mp4",
                                                provider_asset_id=asset)
                                return {**report, "status": "found", "metadata": metadata}, link
                    return {**report, "status": "found", "metadata": metadata}, None
                return {**report, "status": "skipped"}, None
        except httpx.TimeoutException:
            return {"status": "timeout"}, None
        except httpx.RequestError:
            return {"status": "network"}, None
        except (ValueError, TypeError):
            return {"status": "failed"}, None
        return {"status": "skipped"}, None
