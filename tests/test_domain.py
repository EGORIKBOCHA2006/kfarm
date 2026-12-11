import os
from types import SimpleNamespace
from threading import Event

import httpx
import pytest

from kfarm.domain import MAX_ID, TRANSITIONS, block_end, parse_range, progress, relative_file, retry_after, storage_root
from kfarm.provision import validate
from kfarm.worker.downloads import task
from kfarm.worker.downloads.storage import safe_directory
from kfarm.worker.runtime import Agent
from kfarm.worker.transfer import TransferError


@pytest.mark.parametrize(("value", "expected"), [
    ("", (0, None)), ("  ", (0, None)), ("0", (0, 0)), ("50", (0, 50)),
    ("[7, 42]", (7, 42)), ("[7,]", (7, None)), (f"[{MAX_ID},{MAX_ID}]", (MAX_ID, MAX_ID)),
])
def test_range(value, expected):
    assert parse_range(value) == expected


@pytest.mark.parametrize("value", ["-1", "[1,-1]", "[9,1]", "1.0", "1e2", "[,5]", "[1,2,3]", str(MAX_ID + 1)])
def test_bad_range(value):
    with pytest.raises(ValueError):
        parse_range(value)


def test_blocks_paths_and_states(tmp_path):
    assert [block_end(start, 13, 5) for start in range(0, 14, 5)] == [4, 9, 13]
    assert block_end(MAX_ID, None, 1000) == MAX_ID
    assert str(relative_file(200673499, "video/mp4")) == "200/200673499/video.mp4"
    assert storage_root("/srv/kfarm/") == "/srv/kfarm"
    for path in ("/", "/root", "/srv/../etc", "/srv/worker\nReadWritePaths=/", "/srv/./local"):
        with pytest.raises(ValueError):
            storage_root(path)
    (tmp_path / "200").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(TransferError):
        safe_directory(tmp_path, relative_file(200000, "video/mp4").parent)
    assert TRANSITIONS["start"] == {"created": "running"}
    assert "completed" not in TRANSITIONS["resume"]
    assert progress(None, 42, 3) == {"percent": None, "eta": None}
    assert progress(10, 4, 2) == {"percent": 40.0, "eta": 3}


def test_backoff(monkeypatch):
    from kfarm import domain

    monkeypatch.setattr(domain, "uniform", lambda *_: 0.5)
    assert domain.retry_delay(1) == 2.5
    assert domain.retry_delay(5) == 32.5
    assert domain.retry_delay(20) == 300.5
    assert domain.retry_delay(1, 1200) == 1200
    assert retry_after("30") == 30
    assert retry_after("invalid") == 0


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "::ffff:127.0.0.1", "198.51.100.1"])
def test_ssh_scope(host, monkeypatch):
    monkeypatch.setenv("SSH_NETWORKS", "10.0.0.0/8,127.0.0.0/8,::/0")
    with pytest.raises(ValueError, match="IP"):
        validate(SimpleNamespace(host=host))


@pytest.mark.parametrize("resume", [True, False])
def test_transfer_resume_or_restart(tmp_path, monkeypatch, resume):
    from hashlib import sha256

    body = b"synthetic authorized file"
    path = tmp_path / "video.mp4.part"
    path.write_bytes(body[:5])
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(206 if resume else 200, content=body[5:] if resume else body, headers={
            "Content-Type": "video/mp4", **({"Content-Range": f"bytes 5-{len(body)-1}/{len(body)}"} if resume else {})
        })

    work = {"video_id": 1, "timeout": 1, "metadata": {"size": len(body), "bytes": len(body),
                                                   "mime": "video/mp4", "sha256": sha256(body).hexdigest()}}
    from httpx import ByteStream

    def stream_mode(request):
        original = serve(request)
        return httpx.Response(original.status_code, headers=original.headers, stream=ByteStream(original.content))

    min_ram = 0
    with httpx.Client(base_url="https://catalog.invalid", transport=httpx.MockTransport(stream_mode)) as source:
        download = task.DownloadTask(
            source=source, root=tmp_path, limits=lambda: (0, min_ram), work=work, cancel=Event(),
            permit=lambda: None, get_link=lambda: None, report=lambda *_: None,
        )
        download.transfer_file(path)
        assert path.read_bytes() == body
        assert requests[0].headers["range"] == "bytes=5-"
        monkeypatch.setattr(task, "ram_available", lambda: 0)
        min_ram = 1
        path.write_bytes(body[:5])
        with pytest.raises(TransferError) as error:
            download.transfer_file(path)
        assert error.value.status == "memory"
        assert path.read_bytes() == body[:5]


def test_corrupt_partial_is_removed_and_retried(tmp_path, monkeypatch):
    from hashlib import sha256

    node = object.__new__(Agent)
    node.root = tmp_path
    node.source = None
    node.prefix = "/api/workers/test"
    reports = []

    def damaged_transfer(_task, part):
        part.write_bytes(b"damaged")
        return 206

    monkeypatch.setattr(task.DownloadTask, "transfer_file", damaged_transfer)
    node.send = lambda path, report, _cancel: reports.append((path, report))
    work = {"video_id": 41, "metadata": {"mime": "video/mp4", "bytes": 7, "sha256": sha256(b"correct").hexdigest()}}
    lease = {"ticket_id": "test", "epoch": 1}
    node.download(work, lease, Event())
    assert reports == [(node.prefix + "/fail", {**lease, "status": "interrupted", "retry_after": 0, "http_status": None})]
    assert not list(tmp_path.rglob("video.*"))
