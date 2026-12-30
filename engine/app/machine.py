"""How much of this computer a heavy job may take."""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path

from . import config

GB = 1_000_000_000


@lru_cache(maxsize=1)
def total_memory() -> int:
    """Bytes of memory available to this process at most, or 0 if unknown."""
    try:
        if sys.platform == "win32":
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            *((name, ctypes.c_ulonglong) for name in (
                                "total", "available", "page_total", "page_available",
                                "virtual_total", "virtual_available", "extended"))]

            status = Status()
            status.length = ctypes.sizeof(Status)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return 0
            return int(status.total)
        total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return 0
    try:
        # A container can be allowed less than the host has.
        total = min(total, int(Path("/sys/fs/cgroup/memory.max").read_text()))
    except (OSError, ValueError):
        pass
    return total


def video_slots() -> int:
    """How many videos to encode at once.

    One encode already spreads over about four cores well, so more than one per
    four only makes them take turns. The user's own limit still applies on top.
    """
    return max(1, min((os.cpu_count() or 1) // 4, config.worker_concurrency()))


def video_memory_budget() -> int:
    """At most a quarter of the machine's memory, for all encodes together."""
    return total_memory() // 4
