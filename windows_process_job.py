"""Own normal Windows descendants before resuming an approved command.

Uses documented Job Objects and Toolhelp thread enumeration. This controls
CreateProcess descendants, not external services or brokered side effects.
"""

import ctypes as c
from ctypes import wintypes as w
import os
import subprocess
from threading import Event
from time import monotonic


class BasicLimits(c.Structure):
    _fields_ = [("user_time", c.c_longlong), ("job_time", c.c_longlong), ("flags", w.DWORD),
                ("min_working", c.c_size_t), ("max_working", c.c_size_t), ("active_limit", w.DWORD),
                ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]


class IoCounters(c.Structure):
    _fields_ = [(name, c.c_ulonglong) for name in ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]


class ExtendedLimits(c.Structure):
    _fields_ = [("basic", BasicLimits), ("io", IoCounters), ("process_memory", c.c_size_t),
                ("job_memory", c.c_size_t), ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]


class Accounting(c.Structure):
    _fields_ = [(name, c.c_longlong) for name in ("user", "kernel", "period_user", "period_kernel")]
    _fields_ += [(name, w.DWORD) for name in ("faults", "total", "active", "terminated")]


class ThreadEntry(c.Structure):
    _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("thread", w.DWORD), ("owner", w.DWORD),
                ("base_priority", w.LONG), ("delta_priority", w.LONG), ("flags", w.DWORD)]


class WindowsProcessJob:
    def __init__(self):
        if os.name != "nt":
            raise OSError("Windows Job Objects require Windows")
        self.api = c.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([c.c_void_p, w.LPCWSTR], w.HANDLE),
            "SetInformationJobObject": ([w.HANDLE, c.c_int, c.c_void_p, w.DWORD], w.BOOL),
            "QueryInformationJobObject": ([w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p], w.BOOL),
            "AssignProcessToJobObject": ([w.HANDLE, w.HANDLE], w.BOOL),
            "TerminateJobObject": ([w.HANDLE, w.UINT], w.BOOL),
            "OpenProcess": ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            "CloseHandle": ([w.HANDLE], w.BOOL),
            "CreateToolhelp32Snapshot": ([w.DWORD, w.DWORD], w.HANDLE),
            "Thread32First": ([w.HANDLE, c.POINTER(ThreadEntry)], w.BOOL),
            "Thread32Next": ([w.HANDLE, c.POINTER(ThreadEntry)], w.BOOL),
            "OpenThread": ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            "ResumeThread": ([w.HANDLE], w.DWORD),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes, function.restype = arguments, result
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, c.byref(limits), c.sizeof(limits)):
            error = c.get_last_error()
            self.close()
            raise c.WinError(error)

    def launch(self, argv, **options):
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW | 0x4  # CREATE_SUSPENDED
        process = subprocess.Popen(argv, creationflags=flags, **options)
        try:
            process_handle = self.api.OpenProcess(0x101, False, process.pid)  # SET_QUOTA | TERMINATE
            if not process_handle:
                raise c.WinError(c.get_last_error())
            try:
                if not self.api.AssignProcessToJobObject(self.handle, process_handle):
                    raise c.WinError(c.get_last_error())
            finally:
                self.api.CloseHandle(process_handle)
            snapshot = self.api.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
            if snapshot == c.c_void_p(-1).value:
                raise c.WinError(c.get_last_error())
            try:
                entry = ThreadEntry()
                entry.size = c.sizeof(entry)
                present, resumed = self.api.Thread32First(snapshot, c.byref(entry)), False
                while present:
                    if entry.owner == process.pid:
                        thread = self.api.OpenThread(0x2, False, entry.thread)
                        if not thread:
                            raise c.WinError(c.get_last_error())
                        try:
                            if self.api.ResumeThread(thread) == 0xFFFFFFFF:
                                raise c.WinError(c.get_last_error())
                            resumed = True
                        finally:
                            self.api.CloseHandle(thread)
                        break
                    present = self.api.Thread32Next(snapshot, c.byref(entry))
                if not resumed:
                    raise OSError("Could not resume the owned command thread")
            finally:
                self.api.CloseHandle(snapshot)
            return process
        except BaseException:
            process.kill()
            process.wait(timeout=3)
            self.terminate()
            self.close()
            raise

    def active(self):
        state = Accounting()
        if not self.api.QueryInformationJobObject(self.handle, 1, c.byref(state), c.sizeof(state), None):
            raise c.WinError(c.get_last_error())
        return state.active

    def terminate(self, timeout=5):
        if self.active() and not self.api.TerminateJobObject(self.handle, 1):
            return False
        deadline = monotonic() + timeout
        while self.active():
            if monotonic() >= deadline:
                return False
            Event().wait(0.01)
        return True

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None
