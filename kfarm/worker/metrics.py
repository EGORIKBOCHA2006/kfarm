"""Worker resource measurements and cgroup memory limits."""

import os
import shutil
import time
from pathlib import Path

import psutil

from ..domain import VERSION


def ram_available():
    available = psutil.virtual_memory().available
    group = Path("/sys/fs/cgroup")
    try:
        relative = next(line.split("::", 1)[1] for line in Path("/proc/self/cgroup").read_text().splitlines()
                        if line.startswith("0::")).lstrip("/")
        current = group / relative
        if not current.is_relative_to(group) or ".." in current.parts:
            current = group
        for directory in (current, *[path for path in current.parents if path.is_relative_to(group)]):
            cap = (directory / "memory.max").read_text().strip()
            if cap != "max":
                available = min(available, max(0, int(cap) - int((directory / "memory.current").read_text())))
    except (OSError, ValueError, StopIteration):
        pass
    return available


def metrics(root, inflight):
    disk, memory = shutil.disk_usage(root), psutil.virtual_memory()
    io, net = psutil.disk_io_counters(), psutil.net_io_counters()
    process = psutil.Process()
    return {
        "version": VERSION, "cpu": psutil.cpu_percent(), "ram_percent": memory.percent,
        "ram_free": ram_available(), "ram_total": memory.total, "swap_used": psutil.swap_memory().used,
        "disk_free": disk.free, "disk_total": disk.total,
        "net_rx": net.bytes_recv if net else 0, "net_tx": net.bytes_sent if net else 0,
        "disk_read": io.read_bytes if io else 0, "disk_write": io.write_bytes if io else 0,
        "load": os.getloadavg()[0], "open_files": process.num_fds(),
        "active_connections": len(process.net_connections(kind="inet")),
        "uptime": int(time.time() - process.create_time()), "inflight": inflight,
    }
