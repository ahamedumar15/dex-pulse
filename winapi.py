"""Small Windows helpers used by allow-listed actions (ctypes, no extra dependencies).

Privacy: windows are matched by process id only. Window titles and contents are
never read.
"""
import ctypes
import sys
from ctypes import wintypes

IS_WINDOWS = sys.platform == "win32"

WM_CLOSE = 0x0010
GW_OWNER = 4
SHERB_NOCONFIRMATION, SHERB_NOPROGRESSUI, SHERB_NOSOUND = 0x1, 0x2, 0x4


def post_close_to_windows(pids: set[int]) -> int:
    """Post WM_CLOSE to the visible top-level windows of these processes.

    This is what clicking X does: the app can still ask to save. Returns how many
    windows were asked to close.
    """
    if not IS_WINDOWS:
        return 0
    user32 = ctypes.windll.user32
    posted = 0

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def on_window(hwnd, _lparam):
        nonlocal posted
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, GW_OWNER):
            if user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
                posted += 1
        return True

    user32.EnumWindows(on_window, 0)
    return posted


class _SHQUERYRBINFO(ctypes.Structure):
    # shellapi.h packs this to 1 byte only on 32-bit Windows
    if ctypes.sizeof(ctypes.c_void_p) == 4:
        _pack_ = 1
    _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_int64), ("i64NumItems", ctypes.c_int64)]


def recycle_bin_info() -> dict | None:
    """{'items': n, 'size_mb': x} for all drives, or None if unavailable."""
    if not IS_WINDOWS:
        return None
    info = _SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) != 0:
        return None
    return {"items": int(info.i64NumItems), "size_mb": round(info.i64Size / 1024 / 1024)}


def empty_recycle_bin() -> None:
    """Empty the Recycle Bin on all drives, with no dialog. Raises OSError on failure."""
    if not IS_WINDOWS:
        raise OSError("the Recycle Bin is only available on Windows")
    hr = ctypes.windll.shell32.SHEmptyRecycleBinW(None, None,
                                                  SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND)
    if hr != 0 and (recycle_bin_info() or {}).get("items"):
        raise OSError(f"SHEmptyRecycleBinW failed (HRESULT {hr & 0xFFFFFFFF:#010x})")
