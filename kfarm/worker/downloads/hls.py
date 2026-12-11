"""Fetch an authorized Kinescope HLS VOD and remux local segments into MP4."""

import logging
import math
import re
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit

import m3u8

from ...domain import hls_resource_url

MIB = 1024**2
MAX_SOURCE = 8 * 1024 * MIB
MAX_SEGMENTS = 12000
MAX_FFMPEG_SECONDS = 6 * 60 * 60
REDIRECTS = {301, 302, 303, 307, 308}
SEGMENT_EXTENSIONS = {".mp4", ".m4s", ".ts", ".aac", ".m4a"}
LOG = logging.getLogger(__name__)


class HLSError(Exception):
    def __init__(self, status):
        self.status = status


def parse_range(value, previous_end=None):
    if not value:
        return None
    match = re.fullmatch(r"([0-9]{1,10})(?:@([0-9]{1,15}))?", value)
    if not match:
        raise HLSError("integrity")
    length = int(match[1])
    start = int(match[2]) if match[2] is not None else previous_end
    if start is None or not 0 < length <= 64 * MIB:
        raise HLSError("integrity")
    return start, start + length - 1


def choices(master, url):
    if not master.is_variant:
        return [(master, url)]
    variants = [item for item in master.playlists if item.stream_info.resolution]
    if not variants:
        raise HLSError("skipped")

    def rank(item):
        width, height = item.stream_info.resolution
        return width * height, item.stream_info.bandwidth or 0

    selected = max(variants, key=rank)
    tracks = [(None, urljoin(url, selected.uri))]
    audio = [entry for entry in selected.media if entry.type == "AUDIO" and entry.uri]
    if audio:
        best = next((entry for entry in audio if entry.default == "YES"), audio[0])
        tracks.append((None, urljoin(url, best.uri)))
    return tracks


class HLSDownload:
    def __init__(self, client, timeout, permit, check_resources, progress, response_error):
        self.client = client
        self.timeout = timeout
        self.permit = permit
        self.check_resources = check_resources
        self.progress = progress
        self.response_error = response_error
        self.staged = 0
        self.last_progress = time.monotonic()

    def fetch(self, url, output=None, requested=None):
        headers = {"Accept-Encoding": "identity"}
        limit = 64 * MIB if output else 2 * MIB
        if requested:
            start, end = requested
            headers["Range"] = f"bytes={start}-{end}"
            limit = end - start + 1
        for _ in range(5):
            if not hls_resource_url(url):
                raise HLSError("forbidden")
            self.check_resources(0)
            self.permit()
            with self.client.stream("GET", url, headers=headers, timeout=self.timeout, follow_redirects=False) as response:
                self.response_error(response)
                if response.status_code in REDIRECTS and response.headers.get("Location"):
                    url = urljoin(url, response.headers["Location"])
                    continue
                if response.status_code != (206 if requested else 200) or (
                    response.headers.get("Content-Encoding", "identity").lower() != "identity"
                ):
                    raise HLSError("failed")
                if requested and not re.fullmatch(fr"bytes {start}-{end}/[0-9]+", response.headers.get("Content-Range", "")):
                    raise HLSError("integrity")
                length = response.headers.get("Content-Length")
                if length is not None and (not length.isdecimal() or len(length) > 10 or int(length) > limit):
                    raise HLSError("integrity")
                expected = limit if requested else (int(length) if length is not None else None)
                if output:
                    with output.open("xb") as target:
                        self.read(response, limit, expected, target)
                    return None, url
                return self.read(response, limit, expected), url
        raise HLSError("forbidden")

    def read(self, response, limit, expected, target=None):
        data = bytearray() if target is None else None
        read = 0
        deadline = time.monotonic() + self.timeout
        for chunk in response.iter_raw(chunk_size=256 * 1024):
            self.check_resources(len(chunk) if target else 0)
            if time.monotonic() > deadline:
                raise HLSError("timeout")
            read += len(chunk)
            if read > limit:
                raise HLSError("integrity")
            if target:
                self.staged += len(chunk)
                if self.staged > MAX_SOURCE:
                    raise HLSError("skipped")
                target.write(chunk)
                if time.monotonic() - self.last_progress >= 2:
                    self.progress(self.staged)
                    self.last_progress = time.monotonic()
            else:
                data.extend(chunk)
        if read == 0 or (expected is not None and expected != read):
            raise HLSError("interrupted")
        return data

    def playlist(self, url):
        data, base = self.fetch(url)
        try:
            text = data.decode("utf-8-sig")
            if not text.startswith("#EXTM3U\n") and not text.startswith("#EXTM3U\r\n"):
                raise ValueError
            # Refuse key directives before following any media URIs.
            for line in text.splitlines():
                if line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")) and (
                    not re.fullmatch(r"#EXT-X-KEY:METHOD=NONE\s*", line)
                ):
                    raise HLSError("forbidden")
            return m3u8.loads(text, uri=base), base
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            raise HLSError("integrity") from error

    def stage_track(self, playlist, base, directory, track):
        if (playlist.is_variant or not playlist.is_endlist or not playlist.target_duration
                or playlist.is_i_frames_only or not 0 < len(playlist.segments) <= MAX_SEGMENTS):
            raise HLSError("skipped")
        lines = ["#EXTM3U", "#EXT-X-VERSION:6", f"#EXT-X-TARGETDURATION:{int(playlist.target_duration)}",
                 f"#EXT-X-MEDIA-SEQUENCE:{int(playlist.media_sequence or 0)}"]
        section = None
        previous_uri = None
        previous_end = None

        def stage(uri, index, span):
            if not isinstance(uri, str) or not uri:
                raise HLSError("integrity")
            url = urljoin(base, uri)
            extension = Path(urlsplit(url).path).suffix.lower()
            if extension not in SEGMENT_EXTENSIONS:
                raise HLSError("skipped")
            filename = f"track{track}-{index}{extension}"
            self.fetch(url, directory / filename, span)
            return filename

        for index, segment in enumerate(playlist.segments):
            if segment.gap_tag or not math.isfinite(segment.duration) or segment.duration <= 0 or not segment.uri:
                raise HLSError("integrity")
            if segment.discontinuity:
                lines.append("#EXT-X-DISCONTINUITY")
            init = segment.init_section
            if init and section != (init.uri, init.byterange):
                filename = stage(init.uri, f"init{index}", parse_range(init.byterange))
                lines.append(f'#EXT-X-MAP:URI="{filename}"')
                section = init.uri, init.byterange
            span = parse_range(segment.byterange, previous_end if segment.uri == previous_uri else None)
            filename = stage(segment.uri, index, span)
            previous_uri = segment.uri
            previous_end = span[1] + 1 if span else None
            lines.extend([f"#EXTINF:{segment.duration:.9f},", filename])
        lines.append("#EXT-X-ENDLIST")
        target = directory / f"track{track}.m3u8"
        target.write_text("\n".join(lines) + "\n")
        return target

    def run_ffmpeg(self, binary, args, timeout, *, phase):
        start = time.monotonic()
        command = [binary, "-nostdin", "-hide_banner", "-loglevel", "error", *args]
        with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            LOG.info("FFmpeg %s: started (pid=%d, timeout=%.0fs)", phase, process.pid, timeout)
            try:
                while process.poll() is None:
                    self.check_resources(0)
                    if time.monotonic() - start > timeout:
                        LOG.warning("FFmpeg %s: timed out after %.1fs (pid=%d)",
                                    phase, time.monotonic() - start, process.pid)
                        raise HLSError("timeout")
                    time.sleep(0.2)
                if process.returncode:
                    LOG.warning("FFmpeg %s: exited with code %d (pid=%d)",
                                phase, process.returncode, process.pid)
                    self.check_resources(0)
                    raise HLSError("integrity")
                LOG.info("FFmpeg %s: finished in %.1fs (pid=%d)",
                         phase, time.monotonic() - start, process.pid)
            finally:
                if process.poll() is None:
                    process.kill()

    def download(self, url, destination, *, on_phase=None):
        binary = shutil.which("ffmpeg")
        if not binary:
            raise HLSError("failed")
        master, base = self.playlist(url)
        with TemporaryDirectory(prefix=".hls-", dir=destination.parent) as temp:
            directory = Path(temp)
            tracks = []
            duration = 0
            for index, (playlist, track_url) in enumerate(choices(master, base)):
                if on_phase:
                    on_phase("video" if index == 0 else "audio", self.staged)
                playlist, track_url = (playlist, track_url) if playlist is not None else self.playlist(track_url)
                tracks.append(self.stage_track(playlist, track_url, directory, index))
                duration = max(duration, sum(segment.duration for segment in playlist.segments))
            self.check_resources(self.staged + 8 * MIB)
            result = directory / "assembled.mp4"
            inputs = []
            for track in tracks:
                inputs += ["-protocol_whitelist", "file", "-threads", "1", "-i", str(track)]
            audio = "1:a:0" if len(tracks) == 2 else "0:a:0?"
            # Full decoding can take minutes on the worker even when every HTTP request is fast.
            limit = min(MAX_FFMPEG_SECONDS, max(180, self.timeout * 15, duration))
            if on_phase:
                on_phase("assembling", self.staged)
            self.run_ffmpeg(binary, [*inputs, "-map", "0:v:0", "-map", audio, "-c", "copy", "-movflags",
                                     "+faststart", str(result)], limit, phase="assembly")
            if on_phase:
                on_phase("verifying", self.staged)
            self.run_ffmpeg(binary, ["-xerror", "-protocol_whitelist", "file", "-threads", "1",
                                     "-i", str(result), "-f", "null", "-"], limit, phase="verification")
            if not 0 < result.stat().st_size <= MAX_SOURCE:
                raise HLSError("integrity")
            result.replace(destination)
        return 200
