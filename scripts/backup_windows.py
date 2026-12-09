import ctypes
from ctypes import wintypes as w
import os
from pathlib import Path
import shutil
import msvcrt

k = ctypes.WinDLL("kernel32", use_last_error=True)
u = ctypes.WinDLL("user32", use_last_error=True)
k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
k.CreateFileW.restype = w.HANDLE
k.CloseHandle.argtypes = [w.HANDLE]
k.DeviceIoControl.argtypes = [w.HANDLE, w.DWORD, ctypes.c_void_p, w.DWORD, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
k.GetVolumeInformationW.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.POINTER(w.DWORD), ctypes.POINTER(w.DWORD), w.LPWSTR, w.DWORD]
k.GetVolumeNameForVolumeMountPointW.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD]
k.GetDriveTypeW.argtypes = [w.LPCWSTR]
u.GetAncestor.argtypes = [w.HWND, w.UINT]
u.GetAncestor.restype = w.HWND
INVALID = ctypes.c_void_p(-1).value

def extended(path):
    return "\\\\?\\" + os.path.abspath(path)

def check_path(path):
    path = Path(os.path.abspath(path))
    if str(path).startswith("\\\\") or ":" in str(path)[2:]:
        raise RuntimeError("Chemin local Windows attendu.")
    for item in (path, *path.parents):
        if not item.exists() and not item.is_symlink():
            continue
        attrs = item.lstat().st_file_attributes
        if attrs & (0x400 | 0x1000 | 0x4000 | 0x40000 | 0x400000):
            raise RuntimeError(f"Lien, fichier EFS ou fichier cloud non disponible : {item.name}")
    return path

def volume_info(root):
    root = str(Path(root).anchor)
    label, fs, guid = (ctypes.create_unicode_buffer(1024) for _ in range(3))
    serial, maximum, flags = w.DWORD(), w.DWORD(), w.DWORD()
    if not k.GetVolumeInformationW(root, label, 1024, ctypes.byref(serial), ctypes.byref(maximum), ctypes.byref(flags), fs, 1024):
        raise ctypes.WinError(ctypes.get_last_error())
    if not k.GetVolumeNameForVolumeMountPointW(root, guid, 1024):
        raise ctypes.WinError(ctypes.get_last_error())
    total, _, free = shutil.disk_usage(root)
    return dict(root=root, label=label.value or "Sans nom", filesystem=fs.value, identity=f"{guid.value}:{serial.value:08X}", total=total, free=free)

def usb_key(root):
    root = str(Path(root).anchor)
    if k.GetDriveTypeW(root) != 2:
        raise RuntimeError("La destination n’est pas un support amovible.")
    handle = k.CreateFileW("\\\\.\\" + root[:2], 0, 3, None, 3, 0, None)
    if handle == INVALID:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        query = ctypes.create_string_buffer(12)
        output = ctypes.create_string_buffer(4096)
        returned = w.DWORD()
        if not k.DeviceIoControl(handle, 0x2D1400, query, 12, output, len(output), ctypes.byref(returned), None):
            raise RuntimeError("Impossible de confirmer la connexion USB du support.")
        data = output.raw[:returned.value]
        if len(data) < 32 or int.from_bytes(data[28:32], "little") != 7 or not data[10]:
            raise RuntimeError("Seuls les supports USB à média amovible sont proposés ; les disques fixes sont exclus.")
    finally:
        k.CloseHandle(handle)
    info = volume_info(root)
    info["display"] = f"{info['label']} ({root}) · {info['free'] / 1073741824:.1f} Go libres · {info['filesystem']}"
    return info

def list_usb_keys():
    result = []
    mask = k.GetLogicalDrives()
    for index in range(26):
        if mask & (1 << index):
            try:
                result.append(usb_key(f"{chr(65 + index)}:\\"))
            except (OSError, RuntimeError):
                pass
    return result

def locked_read(path):
    handle = k.CreateFileW(extended(path), 0x80000000, 1, None, 3, 0x08000000, None)
    if handle == INVALID:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        k.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb", buffering=1024 * 1024)

def exclusive_lock(path):
    handle = k.CreateFileW(extended(path), 0xC0000000, 0, None, 4, 0, None)
    if handle == INVALID:
        raise RuntimeError("Une autre opération utilise ce dossier de sauvegarde, ou son accès est refusé.")
    return os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY), "r+b")

class StreamInfo(ctypes.Structure):
    _fields_ = [("size", ctypes.c_longlong), ("name", w.WCHAR * 296)]

k.FindFirstStreamW.argtypes = [w.LPCWSTR, ctypes.c_int, ctypes.POINTER(StreamInfo), w.DWORD]
k.FindFirstStreamW.restype = w.HANDLE
k.FindNextStreamW.argtypes = [w.HANDLE, ctypes.POINTER(StreamInfo)]
k.FindClose.argtypes = [w.HANDLE]

def streams(path):
    result = {"": Path(path).stat().st_size}
    data = StreamInfo()
    handle = k.FindFirstStreamW(extended(path), 0, ctypes.byref(data), 0)
    if handle == INVALID:
        error = ctypes.get_last_error()
        if error in (1, 38, 87):
            return result
        raise ctypes.WinError(error)
    try:
        while True:
            name = data.name
            if name != "::$DATA":
                if not name.startswith(":") or not name.endswith(":$DATA") or "\\" in name or "/" in name:
                    raise RuntimeError("Nom de flux NTFS invalide.")
                result[name] = data.size
            if not k.FindNextStreamW(handle, ctypes.byref(data)):
                if ctypes.get_last_error() != 38:
                    raise ctypes.WinError(ctypes.get_last_error())
                break
    finally:
        k.FindClose(handle)
    return result

def fingerprint(path):
    stat = Path(path).stat(follow_symlinks=False)
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]

class PowerGuard:
    def __init__(self, hwnd):
        self.hwnd = u.GetAncestor(w.HWND(hwnd), 2) or hwnd
        self.active = False
        self.callback = None
        self.previous = None
        self.install()

    def install(self):
        callback_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        setter = u.SetWindowLongPtrW
        setter.argtypes = [w.HWND, ctypes.c_int, ctypes.c_void_p]
        setter.restype = ctypes.c_void_p
        u.CallWindowProcW.argtypes = [ctypes.c_void_p, w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        u.CallWindowProcW.restype = ctypes.c_ssize_t

        def procedure(hwnd, message, wp, lp):
            if message == 0x11 and self.active:
                return 0
            return u.CallWindowProcW(self.previous, hwnd, message, wp, lp)

        self.callback = callback_type(procedure)
        self.previous = setter(self.hwnd, -4, ctypes.cast(self.callback, ctypes.c_void_p))
        if not self.previous:
            self.callback = None

    def set(self, active):
        self.active = active
        k.SetThreadExecutionState(0x80000001 if active else 0x80000000)
        if active:
            u.ShutdownBlockReasonCreate(w.HWND(self.hwnd), w.LPCWSTR("RZU Backup Manager : sauvegarde vérifiée en cours."))
        else:
            u.ShutdownBlockReasonDestroy(w.HWND(self.hwnd))

    def close(self):
        self.set(False)
        if self.previous:
            u.SetWindowLongPtrW(self.hwnd, -4, self.previous)
            self.previous = None

# Copyright © 2026 RZU Informatique
