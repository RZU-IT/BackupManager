BACKGROUND = "#111e23"
PANEL = "#192c33"
RAISED = "#23404a"
BORDER = "#315360"
ACCENT = "#64d6b7"
TEXT = "#ecf6f3"
MUTED = "#9dbbb9"
WARNING = "#e8c17c"
VERSION = "2.1.0-dev"
REPOSITORY = "https://github.com/RZU-IT/BackupManager"


def style_window(window):
    import sys

    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    window.update_idletasks()
    ancestor = ctypes.windll.user32.GetAncestor
    ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
    ancestor.restype = wintypes.HWND
    handle = ancestor(window.winfo_id(), 2)
    enabled = ctypes.c_int(1)
    set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
    set_attribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    set_attribute.restype = wintypes.LONG
    set_attribute(handle, 20, ctypes.byref(enabled), ctypes.sizeof(enabled))
