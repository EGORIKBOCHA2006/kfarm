import json
from hashlib import md5, sha256
from threading import Event
from uuid import uuid4

import httpx
import pytest

from kfarm.worker.runtime import Agent
from kfarm.domain import file_path, media_url
from kfarm.kinescope import Kinescope
from kfarm.public_kinescope import PublicKinescope

VIDEO = str(uuid4())
PROJECT = str(uuid4())
ASSET = str(uuid4())
BODY = b"authorized synthetic fixture"
MD5 = md5(BODY, usedforsecurity=False).hexdigest()
LINK = "https://s3.kinescope.io/example/original.mp4?signature=synthetic-fixture"


def test_public_metadata_is_shared_but_owned_hls_is_not():
    playlist = f"https://kinescope.io/{VIDEO}/master.m3u8"
    metadata = {
        "@type": "VideoObject",
        "name": "Example",
        "embedUrl": f"https://kinescope.io/embed/{VIDEO}",
        "contentUrl": playlist,
    }
    html = f'<script type="application/ld+json">{json.dumps(metadata)}</script>'
    provider = PublicKinescope("admin", "7:7", allow_public_hls=True)
    provider.client.close()
    transport = httpx.MockTransport(lambda _: httpx.Response(
        200, stream=httpx.ByteStream(html.encode()), headers={"Content-Type": "text/html"},
    ))
    with httpx.Client(transport=transport) as provider.client:
        assert provider.allows_account("operator")
        report, link = provider.inspect(7, 5, account="operator")
        assert report["status"] == "found"
        assert report["metadata"]["download_allowed"] is False
        assert link is None

        report, link = provider.inspect(7, 5, account="admin")
        assert report["metadata"]["download_allowed"] is True
        assert link == playlist


def source(tmp_path):
    token_file = tmp_path / "test-token"
    map_file = tmp_path / "test-map"
    token_file.write_text("test-token-for-fixtures")
    map_file.write_text(json.dumps({"7": VIDEO}))
    return Kinescope("test-owner", token_file, map_file, PROJECT)


def fixture(project=PROJECT, link=LINK):
    return {"data": {"title": "Authorized video", "id": VIDEO, "project_id": project, "status": "done",
                     "assets": [{"quality": "original", "download_link": link, "url": LINK,
                                 "filetype": "mp4", "file_size": len(BODY), "md5": MD5,
                                 "video_id": VIDEO, "id": ASSET}]}}


def mock_provider(provider, result, requests=None):
    provider.client.close()

    def serve(request):
        if requests is not None:
            requests.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(result).encode()))

    provider.client = httpx.Client(base_url="https://api.kinescope.io", transport=httpx.MockTransport(serve))


def test_api_resolves_only_mapped_video_and_prefers_download_link(tmp_path):
    provider = source(tmp_path)
    requests = []
    mock_provider(provider, fixture(), requests)
    try:
        assert provider.inspect(8, 8) == ({"status": "not_found"}, None)
        assert not requests
        report, url = provider.inspect(7, 8)
        assert requests[0].url.path == "/v1/videos/" + VIDEO
        assert requests[0].headers["authorization"] == "Bearer " + provider.token
        assert report["metadata"]["provider_md5"] == MD5
        assert report["metadata"]["provider_video_id"] == VIDEO
        assert report["metadata"]["download_allowed"]
        assert url == LINK
        assert LINK not in json.dumps(report)
        mock_provider(provider, fixture(link=""))
        report, url = provider.inspect(7, 8)
        assert report["status"] == "found"
        assert not report["metadata"]["download_allowed"] and url is None
        mock_provider(provider, fixture(project=str(uuid4())))
        assert provider.inspect(7, 8) == ({"http_status": 200, "status": "forbidden"}, None)
    finally:
        provider.client.close()


@pytest.mark.parametrize("url", [
    "http://s3.kinescope.io/e.mp4", "https://s3.kinescope.io.example/e.mp4",
    "https://user@s3.kinescope.io/e.mp4", "https://s3.kinescope.io:444/e.mp4",
    "https://s3.kinescope.io/e.mp4#secret",
])
def test_media_url_rejects_untrusted_origins(url):
    assert media_url(url) is None


def test_agent_fetches_signed_media_without_token_and_records_sha256(tmp_path):
    node = object.__new__(Agent)
    node.root = tmp_path
    node.min_disk = node.min_ram = 0
    node.prefix = "/api/workers/test"
    node.kinescope = lambda *_: {"status": "authorized", "url": LINK}
    node.permit = lambda *_: None
    reports = []
    node.send = lambda path, report, _cancel: reports.append((path, report))

    def serve(request):
        assert str(request.url) == LINK
        assert "Authorization" not in request.headers
        return httpx.Response(200, headers={"Content-Type": "application/octet-stream"},
                              stream=httpx.ByteStream(BODY))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        node.source = client
        metadata = {"bytes": len(BODY), "provider_md5": MD5, "mime": "video/mp4",
                    "provider_video_id": VIDEO, "provider_asset_id": ASSET}
        node.download({"source": "kinescope", "video_id": 7, "timeout": 8, "metadata": metadata}, {}, Event())
    expected = tmp_path / file_path(7, metadata)
    assert expected.read_bytes() == BODY
    assert reports[-1][1]["provider_md5"] == MD5
    assert reports[-1][1]["sha256"] == sha256(BODY).hexdigest()
    assert LINK not in (expected.parent / "metadata.json").read_text()


@pytest.mark.parametrize("delivery", ["file", "hls"])
def test_kinescope_job_pipeline(monkeypatch, tmp_path, delivery):
    import os

    if os.getenv("KFARM_TEST_INTEGRATION") != "1":
        pytest.skip("requires PostgreSQL and RabbitMQ")
    from fastapi.testclient import TestClient

    from kfarm import api
    from kfarm.db import connect, migrate
    from test_integration import create, eventually, lease, login, metrics, user, worker

    migrate()
    account = user()
    wid, auth = worker(account[0], "kinescope")
    peer, peer_auth = worker(account[0], "peer")
    expected = LINK if delivery == "file" else "https://kinescope.io/" + VIDEO + "/master.m3u8"
    provider = source(tmp_path)
    provider.owner = account[1]
    if delivery == "hls":
        provider.hls[7] = expected
    mock_provider(provider, fixture())
    monkeypatch.setattr(api, "Kinescope", lambda *_: provider)
    for name in ("KINESCOPE_OWNER", "KINESCOPE_TOKEN_FILE", "KINESCOPE_ID_MAP", "KINESCOPE_PROJECT"):
        monkeypatch.setenv(name, "fixture")
    with TestClient(api.app, client=("kinescope-test", 55550)) as client:
        _, operator = login(client, account, "kinescope-test")
        registration = client.post("/api/workers/register", params={"worker_id": wid}, headers=auth,
                                   json={**metrics(), "version": "3" if delivery == "hls" else "2"})
        assert registration.status_code == 200
        if delivery == "hls":
            assert client.post("/api/workers/register", params={"worker_id": peer}, headers=peer_auth,
                               json={**metrics(), "version": "2"}).status_code == 200
        jid = create(client, operator, [wid, peer], "[7,7]")
        scan = eventually(lambda: lease(client, wid, auth))
        assert scan["source"] == "kinescope" and scan["next_id"] == 7
        def source_request(endpoint, payload):
            reply = client.post(f"/api/workers/{wid}/kinescope/{endpoint}", headers=auth, json=payload)
            reply.raise_for_status()
            body = reply.json()
            return None if body.get("wait") else body

        scan_lease = {"ticket_id": scan["ticket_id"], "epoch": scan["epoch"]}
        result = eventually(lambda: source_request("check", {**scan_lease, "external_id": 7}))
        assert result["state"] == "done", result
        download = eventually(lambda: lease(client, wid, auth))
        assert download["kind"] == "download"
        assert download["metadata"]["provider_video_id"] == VIDEO
        assert expected not in json.dumps(download)
        assert download["metadata"]["delivery"] == delivery
        download_lease = {"ticket_id": download["ticket_id"], "epoch": download["epoch"]}
        if delivery == "hls":
            assert lease(client, peer, peer_auth) is None
            memory = client.post(f"/api/workers/{wid}/fail", headers=auth,
                                 json={**download_lease, "status": "memory"})
            assert memory.json()["state"] == "released"
            assert client.post(f"/api/workers/{peer}/heartbeat", headers=peer_auth,
                               json={**metrics(), "version": "3"}).status_code == 200
            returned = eventually(lambda: lease(client, peer, peer_auth))
            assert returned["ticket_id"] == download["ticket_id"] and returned["epoch"] > download["epoch"]
            with connect() as db:
                envelope = db.execute("""SELECT priority FROM outbox WHERE ticket_id=%s
                    ORDER BY generation DESC LIMIT 1""", [download["ticket_id"]]).fetchone()
            assert envelope["priority"] == 2
            download_lease = {"ticket_id": returned["ticket_id"], "epoch": returned["epoch"]}
            wid, auth = peer, peer_auth
        result = eventually(lambda: source_request("link", download_lease))
        assert result == {"status": "authorized", "url": expected}
        confirmed = client.post(f"/api/workers/{wid}/complete", headers=auth, json={
            **download_lease, "status": "completed", "bytes": len(BODY),
            "provider_md5": MD5, "sha256": sha256(BODY).hexdigest(),
        })
        assert confirmed.json()["state"] == "done", confirmed.text
        items = client.get(f"/api/jobs/{jid}/items", headers=operator)
        assert expected not in items.text and provider.token not in items.text
        asset_id = download["metadata"]["provider_asset_id"]
        assert items.json()[0]["storage_path"].endswith("/kinescope/" + VIDEO + "/" + asset_id + "/video.mp4")
        with connect() as db:
            envelopes = db.execute("SELECT o.payload FROM outbox o JOIN tickets t ON o.ticket_id=t.id WHERE t.job_id=%s",
                                   [jid]).fetchall()
            assert all(expected not in json.dumps(row) and provider.token not in json.dumps(row) for row in envelopes)
