import asyncio
import os
import re
import threading
import time
from collections import Counter
from hashlib import sha256
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
sample = (Path(__file__).parent / "sample.mp4").read_bytes()
counts = Counter()
lock = threading.Lock()
MAX_SAMPLE = 1024**3
inflight = 0
peak = 0


def count(key):
    with lock:
        counts[key] += 1
        return counts[key]


def size_for(video_id):
    if video_id != 7 and not (os.getenv("MOCK_BULK") == "1" and video_id % 3 == 0):
        return len(sample)
    return max(len(sample) + 8, min(MAX_SAMPLE, int(os.getenv("MOCK_FILE_BYTES", "1048576"))))


def content(video_id):
    yield sample
    trailing = size_for(video_id) - len(sample)
    if trailing >= 8:
        yield (trailing).to_bytes(4, "big") + b"free"
        trailing -= 8
    block = bytes(65536)
    while trailing > 0:
        amount = min(trailing, len(block))
        yield block[:amount]
        trailing -= amount


def filename(video_id):
    hashed = sha256()
    for chunk in content(video_id):
        hashed.update(chunk)
    return hashed.hexdigest()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/_mock/stats")
def stats():
    with lock:
        return {"inflight": inflight, "peak": peak, "requests": sum(counts.values()),
                "media": {str(video): value for (stage, video), value in counts.items() if stage == "media"},
                "range": {str(video): value for (stage, video), value in counts.items() if stage == "range"}}


@app.get("/catalog/{video_id}")
async def catalog(video_id: int):
    global inflight, peak
    with lock:
        inflight += 1
        peak = max(peak, inflight)
    try:
        if os.getenv("MOCK_DELAY"):
            await asyncio.sleep(float(os.environ["MOCK_DELAY"]))
        if video_id == 5:
            await asyncio.sleep(3)
        return catalog_result(video_id)
    finally:
        with lock:
            inflight -= 1


def catalog_result(video_id):
    attempt = count(("catalog", video_id))
    if video_id == 2:
        return Response(status_code=403)
    if video_id == 3 and attempt == 1:
        return Response(status_code=429, headers={"Retry-After": "2"})
    if video_id == 4 and attempt <= 2:
        return Response(status_code=500)
    known = video_id in {1, 3, 5, 6, 7, 8, 9} or (os.getenv("MOCK_BULK") == "1" and video_id % 3 == 0)
    if not known:
        return Response(status_code=404)
    if video_id == 8:
        return JSONResponse({"video_id": video_id, "title": "Скачивание закрыто", "download_allowed": False})
    return JSONResponse({"video_id": video_id, "title": f"Тестовое видео {video_id}", "download_allowed": True,
                         "mime": "video/mp4", "bytes": size_for(video_id), "sha256": filename(video_id)})


@app.get("/media/{video_id}")
def media(video_id: int, request: Request):
    attempt = count(("media", video_id))
    if video_id in {2, 8}:
        return Response(status_code=403)
    known = video_id in {1, 3, 5, 6, 7, 9} or (os.getenv("MOCK_BULK") == "1" and video_id % 3 == 0)
    if not known:
        return Response(status_code=404)
    total = size_for(video_id)
    offset = 0
    use_ranges = video_id != 9
    headers = {"Accept-Ranges": "bytes"} if use_ranges else {}
    if use_ranges and request.headers.get("Range"):
        match = re.fullmatch(r"bytes=(\d+)-", request.headers["Range"])
        if not match or int(match[1]) >= total:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
        offset = int(match[1])
        count(("range", video_id))
        headers["Content-Range"] = f"bytes {offset}-{total - 1}/{total}"
    headers["Content-Length"] = str(total - offset)

    def body():
        skip = offset
        sent = 0
        for chunk in content(video_id):
            if skip >= len(chunk):
                skip -= len(chunk)
                continue
            remainder = chunk[skip:]
            skip = 0
            yield remainder
            sent += len(remainder)
            if video_id == 7 and attempt == 1 and sent > min(total // 2, 300000):
                raise RuntimeError("Искусственный обрыв mock-потока")
            if os.getenv("MOCK_MEDIA_DELAY"):
                time.sleep(float(os.environ["MOCK_MEDIA_DELAY"]))

    return StreamingResponse(body(), status_code=206 if offset else 200, headers=headers, media_type="video/mp4")
