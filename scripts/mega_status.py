import ctypes
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import subprocess
import sys
import time

STATES = {
    0: ("synced", "MEGA déclare ce dossier à jour"),
    1: ("pending", "MEGA : modifications en attente"),
    2: ("syncing", "MEGA : synchronisation en cours"),
    3: ("ignored", "MEGA : dossier ignoré"),
    4: ("paused", "MEGA : synchronisation suspendue"),
    8: ("outside", "Dossier non synchronisé par MEGA"),
    9: ("outside", "Dossier non synchronisé par MEGA"),
    10: ("unknown", "MEGA : état du dossier non vérifiable"),
}

def state_from_code(code):
    state, message = STATES.get(code, ("unknown", "MEGA : réponse inconnue"))
    return dict(state=state, message=message, checked_at=time.time(), code=code)

def query(path, timeout=4):
    args = [sys.executable, "--mega-probe", os.path.abspath(path)] if getattr(sys, "frozen", False) else [sys.executable, str(Path(__file__)), "--probe", os.path.abspath(path)]
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=0x08000000, encoding="utf-8", errors="replace")
        data = json.loads(result.stdout)
        if result.returncode != 0 or data.get("state") not in {value[0] for value in STATES.values()} | {"unavailable"}:
            raise ValueError("Réponse invalide")
        return data
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return dict(state="unavailable", message="MEGA ne répond pas : fermé, indisponible ou délai dépassé", checked_at=time.time())

def probe(path):
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    a = ctypes.WinDLL("advapi32", use_last_error=True)
    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k.OpenProcess.restype = w.HANDLE
    k.GetCurrentProcess.restype = w.HANDLE
    k.CloseHandle.argtypes = [w.HANDLE]
    k.LocalFree.argtypes = [ctypes.c_void_p]
    a.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    a.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD)]
    a.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.LPWSTR)]

    def sid(process):
        token = w.HANDLE()
        if not a.OpenProcessToken(process, 8, ctypes.byref(token)):
            raise OSError("Identité du processus inaccessible")
        try:
            size = w.DWORD()
            a.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
            buffer = ctypes.create_string_buffer(size.value)
            if not a.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
            text = w.LPWSTR()
            if not a.ConvertSidToStringSidW(pointer, ctypes.byref(text)):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                return text.value
            finally:
                k.LocalFree(text)
        finally:
            k.CloseHandle(token)

    own_sid = sid(k.GetCurrentProcess())
    session = w.DWORD()
    if not k.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
        raise OSError("Session Windows inaccessible")
    k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    k.CreateFileW.restype = w.HANDLE
    k.GetNamedPipeServerProcessId.argtypes = [w.HANDLE, ctypes.POINTER(w.ULONG)]
    k.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    k.SetNamedPipeHandleState.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD), ctypes.c_void_p, ctypes.c_void_p]
    k.WriteFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
    k.ReadFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
    for name in (f"MEGAprivacyMEGAsync_{own_sid}_{session.value}", "MEGAprivacyMEGAsync"):
        handle = k.CreateFileW("\\\\.\\pipe\\" + name, 0xC0000000, 0, None, 3, 0x110000, None)
        if handle == ctypes.c_void_p(-1).value:
            continue
        try:
            pid = w.ULONG()
            if not k.GetNamedPipeServerProcessId(handle, ctypes.byref(pid)):
                continue
            process = k.OpenProcess(0x1000, False, pid.value)
            if not process:
                continue
            try:
                image, length = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
                if sid(process) != own_sid or not k.QueryFullProcessImageNameW(process, 0, image, ctypes.byref(length)) or Path(image.value).name.lower() != "megasync.exe":
                    continue
            finally:
                k.CloseHandle(process)
            mode = w.DWORD(2)
            if not k.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None):
                continue
            request = ("P:" + os.path.abspath(path) + "|0\0").encode("utf-16-le")
            written = w.DWORD()
            if not k.WriteFile(handle, request, len(request), ctypes.byref(written), None) or written.value != len(request):
                continue
            response, read = ctypes.create_string_buffer(16), w.DWORD()
            if k.ReadFile(handle, response, len(response), ctypes.byref(read), None):
                text = response.raw[:read.value].decode("utf-16-le").rstrip("\0")
                if text.isdecimal():
                    return state_from_code(int(text))
        finally:
            k.CloseHandle(handle)
    return dict(state="unavailable", message="MEGA fermé ou état du dossier indisponible", checked_at=time.time())

if __name__ == "__main__":
    try:
        print(json.dumps(probe(sys.argv[2])))
    except Exception:
        print(json.dumps(dict(state="unavailable", message="MEGA : contrôle indisponible", checked_at=time.time())))

# Copyright © 2026 RZU Informatique
