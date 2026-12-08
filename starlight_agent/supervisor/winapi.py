"""Thin Windows API helpers for the supervisor (ctypes only, no pywin32).

* SingleInstance  - named mutex ('Local\\StarlightAgentSupervisor'); lock file elsewhere.
* JobObject       - each child gets its own job with KILL_ON_JOB_CLOSE: if the supervisor dies
                    (crash, task kill) the OS kills every worker it started - no orphans - and a
                    hung worker is killed as a whole tree (the venv python.exe is a launcher that
                    runs the real interpreter as a grandchild).
* keep_awake()    - SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) while running.
* send_ctrl_break - graceful stop request to children started with CREATE_NEW_PROCESS_GROUP |
                    CREATE_NO_WINDOW. Such children own a separate (hidden) console, so a plain
                    GenerateConsoleCtrlEvent from the supervisor does not reach them; a tiny helper
                    process attaches to each child's console and raises CTRL_BREAK there.

Every function has a non-Windows fallback (lock file / no-op / SIGTERM) so tests run anywhere.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

log = logging.getLogger("supervisor.winapi")

IS_WINDOWS = os.name == "nt"

ERROR_ALREADY_EXISTS = 183
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    _k32.CreateMutexW.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.SetThreadExecutionState.argtypes = [ctypes.c_uint32]
    _k32.SetThreadExecutionState.restype = ctypes.c_uint32

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


def child_creationflags() -> int:
    return (CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW) if IS_WINDOWS else 0


# --------------------------------------------------------------------------- single instance

class SingleInstance:
    """Process-wide single-instance guard. acquire() -> False if another holder exists."""

    def __init__(self, name: str = "Local\\StarlightAgentSupervisor", lock_dir: Path | None = None):
        self.name = name
        self._handle = None
        self._fh = None
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
        self._lock_path = Path(lock_dir or tempfile.gettempdir()) / f"{safe}.lock"

    def acquire(self) -> bool:
        if self._handle is not None or self._fh is not None:
            return True
        if IS_WINDOWS:
            h = _k32.CreateMutexW(None, False, self.name)
            err = ctypes.get_last_error()
            if not h:
                raise OSError(err, f"CreateMutexW failed ({err})")
            if err == ERROR_ALREADY_EXISTS:
                _k32.CloseHandle(h)
                return False
            self._handle = h
            return True
        import fcntl  # noqa: PLC0415 - posix only

        fh = open(self._lock_path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._handle is not None:
            _k32.CloseHandle(self._handle)
            self._handle = None
        if self._fh is not None:
            try:
                import fcntl  # noqa: PLC0415

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None

    def __enter__(self) -> "SingleInstance":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


# --------------------------------------------------------------------------- job object

class JobObject:
    """Kill-on-close job. Children assigned here die when the supervisor process dies."""

    def __init__(self) -> None:
        self._handle = None
        if not IS_WINDOWS:
            return
        h = _k32.CreateJobObjectW(None, None)
        if not h:
            log.warning("CreateJobObjectW failed (%s) - children will not be auto-killed", ctypes.get_last_error())
            return
        info = _EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _k32.SetInformationJobObject(h, JobObjectExtendedLimitInformation, ctypes.byref(info),
                                            ctypes.sizeof(info)):
            log.warning("SetInformationJobObject failed (%s)", ctypes.get_last_error())
            _k32.CloseHandle(h)
            return
        self._handle = h

    @property
    def active(self) -> bool:
        return self._handle is not None

    def assign(self, proc: subprocess.Popen) -> bool:
        if self._handle is None:
            return False
        ph = getattr(proc, "_handle", None)
        opened = None
        if ph is None:
            opened = _k32.OpenProcess(0x0100 | 0x0001, False, proc.pid)  # SET_QUOTA | TERMINATE
            ph = opened
        try:
            ok = bool(_k32.AssignProcessToJobObject(self._handle, int(ph)))
            if not ok:
                log.warning("AssignProcessToJobObject(pid %s) failed (%s)", proc.pid, ctypes.get_last_error())
            return ok
        finally:
            if opened:
                _k32.CloseHandle(opened)

    def terminate(self, exit_code: int = 1) -> bool:
        """Kill every process in this job (the child AND anything it spawned, e.g. the real
        interpreter behind the venv python.exe launcher)."""
        if self._handle is None:
            return False
        return bool(_k32.TerminateJobObject(self._handle, exit_code))

    def close(self) -> None:
        """Closing the last handle kills every process still in the job."""
        if self._handle is not None:
            _k32.CloseHandle(self._handle)
            self._handle = None


# --------------------------------------------------------------------------- keep awake

def keep_awake(on: bool) -> bool:
    """Prevent idle sleep while the supervisor runs (display may still turn off)."""
    if not IS_WINDOWS:
        return False
    flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
    return _k32.SetThreadExecutionState(flags) != 0


# --------------------------------------------------------------------------- graceful stop

# Runs in a throw-away interpreter: detach from our console, attach to each child's hidden
# console and raise CTRL_BREAK in the child's process group (group id == child pid).
_CTRL_BREAK_HELPER = r"""
import ctypes, sys
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.FreeConsole()
bad = 0
for pid in map(int, sys.argv[1:]):
    if not k.AttachConsole(pid):
        bad += 1
        continue
    k.SetConsoleCtrlHandler(None, True)
    if not k.GenerateConsoleCtrlEvent(1, pid):
        bad += 1
    k.FreeConsole()
sys.exit(1 if bad else 0)
"""


def send_ctrl_break(pids: list[int], timeout: float = 10.0) -> bool:
    """Ask children (our own Popen pids only) to stop gracefully. True if all were signalled."""
    pids = [int(p) for p in pids if p]
    if not pids:
        return True
    if not IS_WINDOWS:
        ok = True
        for pid in pids:
            try:
                os.killpg(pid, signal.SIGTERM)
            except OSError:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    ok = False
        return ok
    try:
        r = subprocess.run([sys.executable, "-I", "-S", "-c", _CTRL_BREAK_HELPER, *map(str, pids)],
                           creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("ctrl-break helper failed: %s", e)
        return False
