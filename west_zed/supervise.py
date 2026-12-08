"""Tie a background command to Zed's lifetime.

`find_zed_pid()` finds the Zed process among our ancestors (Zed task -> shell ->
python). `supervise()` runs a command and, if that Zed process exits first, kills
the command with everything it started.

Run as a script (no package imports, so it works without west_zed on sys.path):
    python supervise.py <zed-pid> <command> [args...]

Its process tree is what `west zed debugserver --stop` kills, so stopping by hand
works the same as without a supervisor.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

IS_WINDOWS = sys.platform == "win32"

# Executable names Zed runs under: zed.exe on Windows, `zed` on macOS and the
# official Linux build, `zed-editor` / `zeditor` in some Linux distro packages.
ZED_NAMES = {"zed", "zed.exe", "zed-editor", "zeditor"}
POLL_SECONDS = 1.0


# --------------------------------------------------------------------------
# Process table: pid -> (parent pid, executable name)


def _process_table_windows() -> Dict[int, Tuple[int, str]]:
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    TH32CS_SNAPPROCESS = 0x2
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return {}
    table: Dict[int, Tuple[int, str]] = {}
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            table[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile)
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return table


def _parent_and_name_posix(pid: int) -> Optional[Tuple[int, str]]:
    proc = Path(f"/proc/{pid}")
    if proc.is_dir():
        try:
            stat = (proc / "stat").read_text()
            # "pid (comm) state ppid ..." -- comm may contain spaces/parens.
            ppid = int(stat[stat.rindex(")") + 2:].split()[1])
            try:
                name = Path(os.readlink(proc / "exe")).name
            except OSError:
                name = stat[stat.index("(") + 1:stat.rindex(")")]
            return ppid, name
        except (OSError, ValueError, IndexError):
            return None
    try:  # macOS / BSD
        out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        ppid, comm = out.split(None, 1)
        return int(ppid), Path(comm).name
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _is_zed(name: str) -> bool:
    return name.lower() in ZED_NAMES


def find_zed_pid(start: Optional[int] = None,
                 lookup: Optional[Callable[[int], Optional[Tuple[int, str]]]] = None) -> Optional[int]:
    """PID of the nearest ancestor process that is Zed, or None (e.g. run from a terminal)."""
    if lookup is None:
        if IS_WINDOWS:
            table = _process_table_windows()
            lookup = table.get
        else:
            lookup = _parent_and_name_posix
    pid = os.getpid() if start is None else start
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        entry = lookup(pid)
        if entry is None:
            return None
        ppid, name = entry
        if _is_zed(name):
            return pid
        pid = ppid
    return None


# --------------------------------------------------------------------------
# Waiting on Zed


class _Watch:
    """Liveness check for one process that survives PID reuse where the OS lets us."""

    def __init__(self, pid: int):
        self.pid = pid
        self._handle = None
        if IS_WINDOWS:
            import ctypes
            from ctypes import wintypes
            self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._k32.OpenProcess.restype = wintypes.HANDLE
            self._k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            self._k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            SYNCHRONIZE = 0x00100000
            # Holding the handle pins this process object, so a reused PID can't fool us.
            self._handle = self._k32.OpenProcess(SYNCHRONIZE, False, pid)
        else:
            self._start = self._start_time()

    def _start_time(self) -> Optional[str]:
        try:
            return Path(f"/proc/{self.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        except (OSError, IndexError):
            return None

    def alive(self) -> bool:
        if IS_WINDOWS:
            if not self._handle:
                return False
            WAIT_TIMEOUT = 0x102
            return self._k32.WaitForSingleObject(self._handle, 0) == WAIT_TIMEOUT
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return self._start is None or self._start_time() == self._start


def _kill_tree(p: subprocess.Popen) -> None:
    if IS_WINDOWS:
        subprocess.call(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        # We are a session leader (started with start_new_session) and the command
        # shares our process group, so this reaches everything it started, and us.
        try:
            os.killpg(os.getpgrp(), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            p.terminate()


def supervise(zed_pid: int, cmd: List[str]) -> int:
    """Run `cmd`; return its exit code, or kill it when Zed exits."""
    zed = _Watch(zed_pid)
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
    while True:
        try:
            return p.wait(timeout=POLL_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        if not zed.alive():
            print(f"west-zed: Zed (pid {zed_pid}) exited; stopping debugserver", flush=True)
            _kill_tree(p)
            return p.wait()


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("usage: supervise.py <zed-pid> <command> [args...]", file=sys.stderr)
        sys.exit(2)
    sys.exit(supervise(int(sys.argv[1]), sys.argv[2:]))
