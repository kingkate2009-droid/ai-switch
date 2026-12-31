"""Check process liveness without signalling a Windows console group."""
import os


def process_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        if os.name != 'nt':
            os.kill(pid, 0)
            return True
        # os.kill(pid, 0) can terminate a Windows process; use a query handle.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # Only dead PID is proof of interruption.
        try:
            exit_code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value == 259
        finally:
            kernel.CloseHandle(handle)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
