"""Sample host availability and physical footprint of studio process groups.

The watchdog samples four times a second during a render, so a sample makes no subprocess: the page counts come from
host_statistics64 (the figures vm_stat prints) and the group members from libproc. Any failed call raises OSError,
which the service treats as no reading, so admission and the watchdog fail closed.
"""

import asyncio
import ctypes
from dataclasses import dataclass
import os
import sys


HOST_VM_INFO64 = 4
_PID_SIZE = ctypes.sizeof(ctypes.c_int)


@dataclass(frozen=True)
class Reading:
    available: int
    footprint: int


class VMStatistics64(ctypes.Structure):
    """vm_statistics64 from <mach/vm_statistics.h>."""

    _fields_ = [
        ("free_count", ctypes.c_uint32),
        ("active_count", ctypes.c_uint32),
        ("inactive_count", ctypes.c_uint32),
        ("wire_count", ctypes.c_uint32),
        *((name, ctypes.c_uint64) for name in (
            "zero_fill_count", "reactivations", "pageins", "pageouts", "faults", "cow_faults", "lookups", "hits",
            "purges",
        )),
        ("purgeable_count", ctypes.c_uint32),
        ("speculative_count", ctypes.c_uint32),
        *((name, ctypes.c_uint64) for name in ("decompressions", "compressions", "swapins", "swapouts")),
        *((name, ctypes.c_uint32) for name in (
            "compressor_page_count", "throttled_count", "external_page_count", "internal_page_count",
        )),
        ("total_uncompressed_pages_in_compressor", ctypes.c_uint64),
    ]


def available_bytes(stats: VMStatistics64, page_size: int) -> int:
    """Free, inactive and purgeable memory as vm_stat reports them: its "Pages free" leaves out speculative pages."""
    free = stats.free_count - stats.speculative_count
    if page_size <= 0 or free < 0:
        raise OSError("implausible host memory statistics")
    return page_size * (free + stats.inactive_count + stats.purgeable_count)


class DarwinMemory:
    def __init__(self):
        if sys.platform != "darwin":
            raise RuntimeError("studio memory telemetry requires macOS")
        system = ctypes.CDLL("/usr/lib/libSystem.dylib")
        system.mach_host_self.restype = ctypes.c_uint32
        system.host_page_size.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_size_t)]
        system.host_statistics64.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p,
                                             ctypes.POINTER(ctypes.c_uint32)]
        self.statistics = system.host_statistics64
        self.host = system.mach_host_self()  # one send right, kept for the life of the service
        page_size = ctypes.c_size_t()
        if system.host_page_size(self.host, ctypes.byref(page_size)) != 0:
            raise RuntimeError("host page size is unavailable")
        self.page_size = page_size.value
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        self.usage = libproc.proc_pid_rusage
        self.usage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        self.members_of = libproc.proc_listpgrppids
        self.members_of.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]

    def _available(self):
        stats = VMStatistics64()
        count = ctypes.c_uint32(ctypes.sizeof(stats) // ctypes.sizeof(ctypes.c_uint32))
        if self.statistics(self.host, HOST_VM_INFO64, ctypes.byref(stats), ctypes.byref(count)) != 0:
            raise OSError("host_statistics64 failed")
        # Mach returns a count of 32-bit words. An older or short reply can
        # omit speculative_count, which would overstate the usable reserve.
        if count.value * 4 < VMStatistics64.speculative_count.offset + 4:
            raise OSError("incomplete host memory statistics")
        return available_bytes(stats, self.page_size)

    def _members(self, group):
        size = 64
        while True:
            pids = (ctypes.c_int * size)()
            found = self.members_of(group, pids, size * _PID_SIZE)
            if found < 0:
                raise OSError(ctypes.get_errno(), "proc_listpgrppids failed")
            if found < size:  # a full buffer may have been cut short
                return pids[:found]
            size *= 4

    def _sample(self, groups):
        available = self._available()
        pids = {os.getpid()}
        for group in groups:
            pids.update(self._members(group))
        footprint = 0
        for pid in pids:
            # RUSAGE_INFO_V0 places ri_phys_footprint after the UUID and seven counters.
            info = (ctypes.c_uint64 * 12)()
            if self.usage(pid, 0, ctypes.byref(info)) == 0:
                footprint += info[9]
        return Reading(available, footprint)

    async def __call__(self, groups):
        return await asyncio.to_thread(self._sample, groups)
