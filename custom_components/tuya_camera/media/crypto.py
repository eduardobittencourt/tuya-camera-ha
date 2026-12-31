"""Tuya LAN framing and authenticated media; no credentials leave memory.

AES-ECB signaling and AES-CBC media are fixed camera wire protocols, not a
choice for new encrypted storage. UDP HMAC is verified before opening media.
Changing these modes would break interoperability with the supported firmware.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import struct
import zlib

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7


def encrypt(key: bytes, data: bytes, iv: bytes | None = None) -> bytes:
    pad = PKCS7(128).padder()
    padded = pad.update(data) + pad.finalize()
    cipher = Cipher(algorithms.AES(key), modes.ECB() if iv is None else modes.CBC(iv)).encryptor()
    return cipher.update(padded) + cipher.finalize()


def decrypt(key: bytes, data: bytes, iv: bytes | None = None) -> bytes:
    if not data or len(data) % 16:
        raise ValueError("Invalid encrypted block length")
    cipher = Cipher(algorithms.AES(key), modes.ECB() if iv is None else modes.CBC(iv)).decryptor()
    plain = cipher.update(data) + cipher.finalize()
    pad = PKCS7(128).unpadder()
    return pad.update(plain) + pad.finalize()


def encrypt_raw(key: bytes, data: bytes) -> bytes:
    """Encrypt aligned AES-ECB blocks without trailing padding (Tuya 3.4 key derivation)."""
    if not data or len(data) % 16:
        raise ValueError("Invalid raw block length")
    return encrypt(key, data)[: len(data)]


def pack_signal(
    key: bytes, seq: int, cmd: int, payload: dict | bytes | None = None, *, version: str = "3.3",
) -> bytes:
    if version == "3.4":
        raw = (
            payload if isinstance(payload, bytes)
            else (json.dumps(payload, separators=(",", ":")).encode() if payload is not None else b"")
        )
        if cmd in (7, 13):
            raw = b"3.4" + bytes(12) + raw
        body = encrypt(key, raw) if raw else b""
        frame = struct.pack("!IIII", 0x55AA, seq, cmd, len(body) + 36) + body
        return frame + hmac.digest(key, frame, hashlib.sha256) + struct.pack("!I", 0xAA55)
    body = encrypt(key, json.dumps(payload, separators=(",", ":")).encode()) if payload is not None else b""
    if cmd == 7:
        body = b"3.3" + bytes(12) + body
    frame = struct.pack("!IIII", 0x55AA, seq, cmd, len(body) + 8) + body
    return frame + struct.pack("!II", zlib.crc32(frame), 0xAA55)


def unpack_signal_bytes(key: bytes, frame: bytes, *, version: str = "3.4") -> tuple[int, bytes]:
    if version != "3.4":
        raise ValueError("Raw signal unpacking is only supported for protocol 3.4")
    if len(frame) < 52:
        raise ValueError("Short LAN frame")
    prefix, _, cmd, length = struct.unpack_from("!IIII", frame)
    if prefix != 0x55AA or not 36 <= length <= 1024 * 1024 or len(frame) != 16 + length:
        raise ValueError("Invalid LAN frame")
    suffix = struct.unpack_from("!I", frame, len(frame) - 4)[0]
    if suffix != 0xAA55 or not hmac.compare_digest(
        hmac.digest(key, frame[:-36], hashlib.sha256), frame[-36:-4],
    ):
        raise ValueError("Invalid LAN checksum")
    body = frame[16:-36]
    if len(body) >= 4 and (len(body) - 4) % 16 == 0:
        body = body[4:]
    if not body:
        return cmd, b""
    plain = decrypt(key, body)
    return cmd, plain


def unpack_signal(key: bytes, frame: bytes, *, version: str = "3.3") -> tuple[int, dict]:
    if version == "3.4":
        cmd, plain = unpack_signal_bytes(key, frame, version="3.4")
        if plain.startswith(b"3.4"):
            plain = plain[15:]
        if not plain:
            return cmd, {}
        try:
            value = json.loads(plain)
        except ValueError:
            return cmd, {}
        return cmd, value if isinstance(value, dict) else {}
    if len(frame) < 24:
        raise ValueError("Short LAN frame")
    prefix, _, cmd, length = struct.unpack_from("!IIII", frame)
    if prefix != 0x55AA or not 8 <= length <= 1024 * 1024 or len(frame) != 16 + length:
        raise ValueError("Invalid LAN frame")
    crc, suffix = struct.unpack_from("!II", frame, len(frame) - 8)
    if suffix != 0xAA55 or zlib.crc32(frame[:-8]) != crc:
        raise ValueError("Invalid LAN checksum")
    body = frame[16:-8]
    if len(body) % 16 in (3, 4):
        body = body[4:]
    if body.startswith(b"3.3"):
        body = body[15:]
    if not body:
        return cmd, {}
    plain = decrypt(key, body)
    try:
        value = json.loads(plain)
    except ValueError:
        return cmd, {}  # IPC acknowledgements may carry opaque binary data.
    return cmd, value if isinstance(value, dict) else {}


def seal(key: bytes, plain: bytes) -> bytes:
    iv = secrets.token_bytes(16)
    return iv + encrypt(key, plain, iv)


def open_record(key: bytes, data: bytes) -> bytes:
    """Decrypt one authenticated media record (IV followed by AES-CBC)."""
    if len(data) < 32:
        raise ValueError("Short media message")
    return decrypt(key, data[16:], data[:16])


def open_media_packet(key: bytes, data: bytes) -> tuple[int, bytes, int | None, int]:
    if len(data) < 32:
        raise ValueError("Short media message")
    msg = decrypt(key, data[16:], data[:16])
    if len(msg) < 40 or msg[:4] == b"\x78\x56\x34\x12":
        return 0, b"", None, 0
    cmd = struct.unpack_from("<I", msg)[0]
    timestamp_ms = struct.unpack_from("<Q", msg, 8)[0]
    sub = msg[32:]
    has_len_header = len(sub) >= 16 and struct.unpack_from("<I", sub)[0] == len(sub) - 4
    # Only audio frames (0x10005) wrap RTP v2; video frames (0x10003) use raw Tuya sub-headers.
    # Require a known G.711 payload type and a non-zero RTP SSRC (bytes 12..16), which is always
    # zero in legacy <IQI headers regardless of 64-bit timestamp values.
    if (
        cmd == 0x10005
        and has_len_header
        and (sub[4] & 0xC0) == 0x80
        and (sub[5] & 0x7F) in (0, 8)
        and sub[12:16] != bytes(4)
    ):
        vpxcc = sub[4]
        rtp_pt = sub[5] & 0x7F
        offset = 16 + 4 * (vpxcc & 0x0F)
        if offset > len(sub):
            return 0, b"", None, 0
        if vpxcc & 0x10:
            if offset + 4 > len(sub):
                return 0, b"", None, 0
            ext_words = struct.unpack_from("!H", sub, offset + 2)[0]
            offset += 4 + 4 * ext_words
            if offset > len(sub):
                return 0, b"", None, 0
        end = len(sub)
        if vpxcc & 0x20:
            pad_len = sub[-1]
            if pad_len == 0 or offset + pad_len > end:
                return 0, b"", None, 0
            end -= pad_len
        return cmd, sub[offset:end], rtp_pt, timestamp_ms
    offset = 16 if has_len_header else 8
    return cmd, sub[offset:], None, timestamp_ms


def open_media(key: bytes, data: bytes) -> tuple[int, bytes]:
    cmd, payload, _, _ = open_media_packet(key, data)
    return cmd, payload


def authenticate(key: bytes, data: bytes) -> bytes:
    return hmac.digest(key, data, hashlib.sha1)
