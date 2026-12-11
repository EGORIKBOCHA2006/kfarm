import json
import re
import shutil
import subprocess
from hashlib import sha256
from threading import Event
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from kfarm.worker.runtime import Agent
from kfarm.worker.transfer import response_error
from kfarm.domain import file_path
from kfarm.worker.downloads.hls import HLSDownload, HLSError, parse_range
from kfarm.kinescope import Kinescope

from test_kinescope import VIDEO, PROJECT, fixture, mock_provider


def test_hls_mapping_is_uuid_bound_and_requires_download_permission(tmp_path):
    token = tmp_path / "token"
    token.write_text("test-only-token")
    mapping = tmp_path / "ids.json"
    manifest = f"https://kinescope.io/{VIDEO}/master.m3u8"
    mapping.write_text(json.dumps({"8": {"video_id": str(uuid4()), "hls_url": manifest}}))
    with pytest.raises(ValueError, match="must match"):
        Kinescope("owner", token, mapping, PROJECT)
    mapping.write_text(json.dumps({"8": {"video_id": VIDEO, "hls_url": manifest}}))
    provider = Kinescope("owner", token, mapping, PROJECT)
    try:
        mock_provider(provider, fixture(link=""))
        report, link = provider.inspect(8, 1)
        assert not report["metadata"]["download_allowed"] and link is None
        mock_provider(provider, fixture())
        report, link = provider.inspect(8, 1)
        assert report["metadata"]["delivery"] == "hls" and link == manifest
        assert manifest not in json.dumps(report)
    finally:
        provider.client.close()


def test_explicit_and_implicit_ranges():
    assert parse_range("10@0") == (0, 9)
    assert parse_range("4", 10) == (10, 13)
    with pytest.raises(HLSError):
        parse_range("4")


@pytest.mark.parametrize("directive", [
    '#EXT-X-KEY:METHOD=AES-128,URI="https://kinescope.io/key"',
    '#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="https://kinescope.io/key"',
])
def test_encrypted_manifests_stop_before_any_media_requests(directive):
    calls = []

    def serve(request):
        calls.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(
            f"#EXTM3U\n{directive}\n#EXT-X-ENDLIST\n".encode()
        ))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        downloader = HLSDownload(client, 1, lambda: None, lambda _: None, lambda _: None, response_error)
        with pytest.raises(HLSError) as exc:
            downloader.playlist("https://kinescope.io/authorized/master.m3u8")
        assert exc.value.status == "forbidden"
    assert len(calls) == 1


def test_hls_mp4_from_validated_ranges(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("requires ffmpeg")
    sample = Path(__file__).parent / "fixtures" / "sample.mp4"
    source = tmp_path / "source.m3u8"
    subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-i", str(sample), "-c", "copy", "-f", "hls",
                    "-hls_segment_type", "fmp4", "-hls_flags", "single_file", "-hls_time", "1",
                    str(source)], check=True)
    observed = []

    def serve(request):
        assert request.url.host == "kinescope.io"
        assert not request.headers.get("authorization")
        if request.url.path.endswith(".m3u8"):
            return httpx.Response(200, stream=httpx.ByteStream(source.read_bytes()))
        data = (tmp_path / Path(request.url.path).name).read_bytes()
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["range"]).groups())
        observed.append((start, end))
        return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"},
                              stream=httpx.ByteStream(data[start:end + 1]))

    node = object.__new__(Agent)
    node.root = tmp_path
    node.min_disk = node.min_ram = 0
    node.prefix = "/api/workers/test"
    node.kinescope = lambda *_: {"status": "authorized", "url": "https://kinescope.io/authorized/source.m3u8"}
    node.permit = lambda *_: None
    reports = []
    node.send = lambda route, report, _cancel: reports.append((route, report))
    metadata = {"delivery": "hls", "provider_video_id": VIDEO, "provider_asset_id": str(uuid4()),
                "mime": "video/mp4", "bytes": None}
    work = {"source": "kinescope", "video_id": 8, "timeout": 2, "metadata": metadata}
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        node.source = client
        node.download(work, {}, Event())
        downloaded_ranges = observed.copy()
        node.download(work, {}, Event())
    path = tmp_path / file_path(8, metadata)
    content = path.read_bytes()
    assert len(observed) > 1 and observed == downloaded_ranges
    assert content[4:8] == b"ftyp"
    assert reports[-1][1]["status"] == "completed" and reports[-1][1]["bytes"] == len(content)
    assert reports[-1][1]["sha256"] == sha256(content).hexdigest()
    assert not list(tmp_path.rglob(".hls-*"))
