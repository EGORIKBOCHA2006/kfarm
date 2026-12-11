"""Inspect one catalog entry and normalize the result."""

import json
import time

import httpx
from pydantic import ValidationError

from ...models import Metadata
from ..transfer import TransferError, check_signal, response_error


def inspect_video(source, video, timeout, cancel):
    start = time.monotonic()
    result = {"external_id": video, "status": "failed"}
    try:
        with source.stream("GET", f"/catalog/{video}", timeout=timeout) as response:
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
