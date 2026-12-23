"""PaperBridge pairing codes and local Windows current-user key storage."""

import base64
import binascii
import os
import re
import secrets

_PREFIX = "PB1-"
_TAG = b"PaperBridge/Link/PB1\x00"
_SIZE = 32
_INVALID = "配对码格式错误，请重新复制完整的 PB1 配对码。"
_DAMAGED = "本机配对信息无效，请重新配对。"


def _encode(raw: bytes) -> str:
    return _PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def new_code() -> str:
    return _encode(secrets.token_bytes(_SIZE))


def decode_code(code: str) -> bytes:
    """Decode a canonical unpadded base64url key, ignoring surrounding whitespace."""
    if not isinstance(code, str):
        raise ValueError(_INVALID)
    code = code.strip()
    if not re.fullmatch(r"PB1-[a-zA-Z0-9_-]{43}", code):
        raise ValueError(_INVALID)
    raw = base64.urlsafe_b64decode(code[len(_PREFIX) :] + "=")
    # Reject alternative encodings with nonzero padding bits.
    if len(raw) != _SIZE or _encode(raw) != code:
        raise ValueError(_INVALID)
    return raw


def _dpapi(data: bytes, *, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("本地保存配对码需要 Windows DPAPI。")
    import ctypes as ct
    from ctypes import wintypes as wt

    class Blob(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("buffer", ct.c_void_p)]

    crypt32 = ct.WinDLL("crypt32.dll", use_last_error=True)
    kernel32 = ct.WinDLL("kernel32.dll", use_last_error=True)
    free = kernel32.LocalFree
    free.argtypes = [ct.c_void_p]
    free.restype = ct.c_void_p
    call = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    call.argtypes = [
        ct.POINTER(Blob),
        ct.POINTER(wt.LPWSTR) if decrypt else wt.LPCWSTR,
        ct.POINTER(Blob),
        ct.c_void_p,
        ct.c_void_p,
        wt.DWORD,
        ct.POINTER(Blob),
    ]
    call.restype = wt.BOOL
    buf = ct.create_string_buffer(data, len(data))
    source = Blob(len(data), ct.addressof(buf))
    output = Blob()
    # CRYPTPROTECT_UI_FORBIDDEN only. Omit CRYPTPROTECT_LOCAL_MACHINE.
    try:
        if not call(ct.byref(source), None, None, None, None, 1, ct.byref(output)):
            operation = "读取" if decrypt else "保存"
            error = ct.get_last_error()
            raise RuntimeError(f"Windows 无法{operation}配对信息（错误 {error}），请检查当前用户。")
        if not output.buffer or not output.size:
            raise RuntimeError(_DAMAGED)
        return ct.string_at(output.buffer, output.size)
    finally:
        ct.memset(ct.addressof(buf), 0, len(data))
        if output.buffer:
            ct.memset(output.buffer, 0, output.size)
            free(output.buffer)


def protect(code: str) -> str:
    """Return an ASCII base64 DPAPI blob for storage on this device."""
    data = _TAG + decode_code(code)
    return base64.b64encode(_dpapi(data, decrypt=False)).decode("ascii")


def unprotect(blob: str) -> str:
    """Read a saved pairing code without accepting a plaintext fallback."""
    if not isinstance(blob, str) or not (0 < len(blob) <= 16384) or not blob.isascii():
        raise ValueError(_DAMAGED)
    try:
        data = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(_DAMAGED) from None
    if not data or base64.b64encode(data).decode("ascii") != blob:
        raise ValueError(_DAMAGED)
    raw = _dpapi(data, decrypt=True)
    if len(raw) != len(_TAG) + _SIZE or not raw.startswith(_TAG):
        raise ValueError(_DAMAGED)
    return _encode(raw[len(_TAG) :])
