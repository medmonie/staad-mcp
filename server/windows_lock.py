"""Non-blocking coordination between STAAD MCP processes in one Windows session (taken from the CSI MCP)."""
import contextlib
import ctypes
import os
from ctypes import wintypes


class LockBusy(RuntimeError):
    """Another STAAD MCP process holds the lock (or died holding it). Its own type, so a caller
    can tell it from an error raised by the work done under the lock."""


@contextlib.contextmanager
def exclusive(name: str):
    if os.name != "nt":
        yield
        return
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    api.CreateMutexW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.ReleaseMutex.argtypes = api.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = api.CreateMutexW(None, False, "Local\\StaadMcp-" + name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        status = api.WaitForSingleObject(handle, 0)
        if status == 258:
            raise LockBusy("Another STAAD MCP process is busy. This request did not start.")
        if status not in (0, 128):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if status == 128:
                raise LockBusy("An earlier STAAD MCP process exited during an operation. Check STAAD.Pro before retrying.")
            yield
        finally:
            api.ReleaseMutex(handle)
    finally:
        api.CloseHandle(handle)

