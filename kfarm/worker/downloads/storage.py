"""Local file writes and integrity checks for workers."""

import json
import os
from hashlib import md5, sha256

from ..transfer import TransferError, check_signal


CHUNK_BYTES = 256 * 1024


def safe_directory(root, target):
    directory = root
    for part in target.parts:
        directory /= part
        directory.mkdir(mode=0o750, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise TransferError("failed")
    return directory


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_metadata(directory, metadata):
    tmp = directory / "metadata.json.part"
    with securely_open(tmp, "w") as stream:
        json.dump(metadata, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(directory / "metadata.json")


def securely_open(path, mode):
    return open(path, mode, opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, 0o640))


def hashes(path, cancel, check_md5=False):
    sha = sha256()
    provider = md5(usedforsecurity=False) if check_md5 else None
    with securely_open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_BYTES), b""):
            check_signal(cancel)
            sha.update(chunk)
            if provider:
                provider.update(chunk)
    return sha.hexdigest(), provider.hexdigest() if provider else None


def verify_file(path, metadata, cancel):
    if not path.is_file() or path.stat().st_size != metadata["bytes"]:
        return None
    expected_sha, expected_md5 = metadata.get("sha256"), metadata.get("provider_md5")
    if not expected_sha and not expected_md5:
        return None
    actual_sha, actual_md5 = hashes(path, cancel, check_md5=bool(expected_md5))
    if (expected_sha and expected_sha != actual_sha) or (expected_md5 and expected_md5 != actual_md5):
        return None
    return actual_sha, actual_md5
