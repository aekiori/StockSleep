"""Windows-only KIS setup. The GUI never sends credentials or starts monitoring.

The PC launcher can opt in to the current user's DPAPI file. Values remain
available to that Windows user and to the running server. Do not log them.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import json
import os
from pathlib import Path
import tempfile


class CredentialError(Exception):
    """Only fixed text. Never include submitted values or a provider response."""


class _Blob(C.Structure):
    _fields_ = [("size", W.DWORD), ("data", C.c_void_p)]


def key_file() -> Path:
    local = os.environ.get("LOCALAPPDATA", "")
    if os.name != "nt" or not Path(local).is_absolute():
        raise CredentialError("Windows 사용자 폴더를 확인해 줘.")
    return Path(local) / "StockSleep" / "kis-keys.dpapi"


def _dpapi(value: bytes, *, protect: bool) -> bytes:
    if os.name != "nt" or not 0 < len(value) <= 32768:
        raise CredentialError("Windows 키 저장소를 사용할 수 없어.")
    crypt = C.WinDLL("crypt32", use_last_error=True)
    kernel = C.WinDLL("kernel32", use_last_error=True)
    function = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    function.argtypes = [C.POINTER(_Blob), C.c_void_p, C.POINTER(_Blob), C.c_void_p,
                         C.c_void_p, W.DWORD, C.POINTER(_Blob)]
    function.restype = W.BOOL
    kernel.LocalFree.argtypes = [C.c_void_p]
    kernel.LocalFree.restype = C.c_void_p
    buffer = C.create_string_buffer(value)
    source, result = _Blob(len(value), C.addressof(buffer)), _Blob()
    try:
        # CRYPTPROTECT_UI_FORBIDDEN. No machine-wide decryption flag.
        if not function(C.byref(source), None, None, None, None, 1, C.byref(result)):
            raise CredentialError("같은 PC의 Windows 사용자로 키를 다시 저장해 줘.")
        return C.string_at(result.data, result.size)
    finally:
        C.memset(C.addressof(buffer), 0, len(buffer))
        if result.data:
            C.memset(result.data, 0, result.size)
            kernel.LocalFree(result.data)


def _validate(key: str, secret: str) -> None:
    for value in (key, secret):
        if (not isinstance(value, str) or not 1 <= len(value) <= 4096 or
                not value.isascii() or not value.isprintable() or " " in value):
            raise CredentialError("앱키와 앱시크릿을 빈칸이나 줄바꿈 없이 각각 입력해 줘.")
    if key == secret:
        raise CredentialError("앱키와 앱시크릿에 같은 값이 들어갔어.")


def read_keys() -> tuple[str, str]:
    try:
        with key_file().open("rb") as source:
            payload = json.loads(_dpapi(source.read(32769), protect=False))
        if not isinstance(payload, dict) or payload.get("format") != "StockSleep-KIS-v1":
            raise CredentialError("StockSleep 한투 키 파일을 확인해 줘.")
        key, secret = payload["key"], payload["secret"]
        _validate(key, secret)
        return key, secret
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise CredentialError("한투 키를 읽을 수 없어. 같은 Windows 사용자로 키 저장을 진행해 줘.") from None


def save_keys(key: str, secret: str, *, replace: bool = False) -> None:
    _validate(key, secret)
    path = key_file()
    data = json.dumps({"format": "StockSleep-KIS-v1", "key": key, "secret": secret}).encode()
    sealed = _dpapi(data, protect=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="kis-", suffix=".dpapi", delete=False) as temp:
        pending = Path(temp.name)
        try:
            temp.write(sealed)
            temp.flush()
            os.fsync(temp.fileno())
            if _dpapi(sealed, protect=False) != data:
                raise CredentialError("암호화한 키를 다시 확인하지 못했어.")
            temp.close()
            if replace:
                os.replace(pending, path)
            else:
                # On Windows rename refuses a destination that already exists.
                os.rename(pending, path)
        finally:
            temp.close()
            pending.unlink(missing_ok=True)


def main() -> None:
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title("StockSleep · 한국투자증권 연결")
    root.resizable(False, False)
    panel = ttk.Frame(root, padding=24)
    panel.grid(sticky="nsew")
    ttk.Label(panel, text="한투 앱키 저장", font=("맑은 고딕", 16, "bold")).grid(sticky="w")
    ttk.Label(panel, text="KIS Developers에서 발급받은 실전투자용 키 두 개만 입력해 줘.\n"
              "계좌번호, 비밀번호, 인증번호는 입력하지 마.", justify="left").grid(sticky="w", pady=(6, 12))
    entries = []
    for label in ("앱키  ·  App Key", "앱시크릿  ·  App Secret"):
        ttk.Label(panel, text=label).grid(sticky="w", pady=(8, 4))
        field = ttk.Entry(panel, show="●", width=60, exportselection=False)
        field.grid(sticky="ew", ipady=4)
        entries.append(field)
    ttk.Label(panel, text="이 PC의 Windows 사용자 계정으로 암호화해서 저장해.\n"
              "저장만으로 시세 연결이나 알람이 시작되지는 않아.", justify="left").grid(sticky="w", pady=(18, 12))

    def save():
        try:
            replacing = key_file().is_file()
            if replacing and not messagebox.askyesno("키 변경", "기존에 저장한 한투 키를 교체할까?",
                                                     default="no", parent=root):
                return
            save_keys(entries[0].get(), entries[1].get(), replace=replacing)
        except CredentialError as error:
            messagebox.showerror("입력 확인", str(error), parent=root)
            return
        except OSError:
            messagebox.showerror("저장 실패", "Windows 사용자 폴더에 저장하지 못했어.", parent=root)
            return
        for entry in entries:
            entry.delete(0, tk.END)
        messagebox.showinfo("저장 완료", "이 PC에 암호화해서 저장했어. 한투 인증과 시세 수신은 아직 확인 전이야.",
                            parent=root)
        root.destroy()

    buttons = ttk.Frame(panel)
    buttons.grid(sticky="e")
    ttk.Button(buttons, text="취소", command=root.destroy).grid(row=0, column=0, padx=8)
    ttk.Button(buttons, text="이 PC에 저장", command=save).grid(row=0, column=1)
    entries[0].focus_set()
    root.bind("<Escape>", lambda _: root.destroy())
    root.mainloop()


if __name__ == "__main__":
    main()
