"""Transfer failures, cancellation and source HTTP error handling."""

from ..domain import retry_after


class Cancelled(Exception):
    pass


class TransferError(Exception):
    def __init__(self, status, retry_after=0, http_status=None):
        self.status = status
        self.retry_after = retry_after
        self.http_status = http_status


def response_error(response):
    code = response.status_code
    if code in {401, 403, 451}:
        raise TransferError("forbidden", http_status=code)
    if code == 429:
        raise TransferError("rate_limited", retry_after(response.headers.get("Retry-After", "")), code)
    if code >= 500 or code == 408:
        raise TransferError("upstream", retry_after(response.headers.get("Retry-After", "")), code)


def check_signal(cancel):
    if cancel.is_set():
        raise Cancelled
