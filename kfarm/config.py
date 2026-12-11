"""Local mode and account registration settings."""

import os
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit


MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256


def lab():
    return os.getenv("KFARM_LAB") == "1"


def registration_enabled():
    return os.getenv("KFARM_OPEN_REGISTRATION", "1" if lab() else "0") == "1"


def ssh_networks():
    entries = os.getenv("SSH_NETWORKS", "").split(",")
    try:
        return [ip_network(entry.strip()) for entry in entries if entry.strip()]
    except ValueError as error:
        raise ValueError("В SSH_NETWORKS должен быть список CIDR через запятую") from error


def worker_endpoint(origin):
    """Return whether an enrolled remote worker can use the configured address."""
    host = urlsplit(origin).hostname
    if not host or host.lower().rstrip(".") == "localhost":
        return False
    try:
        address = ip_address(host)
    except ValueError:
        return True
    return not (address.is_loopback or address.is_unspecified or address.is_link_local)
