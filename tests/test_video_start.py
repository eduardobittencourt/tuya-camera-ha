"""Start variants against a synthetic protocol-3.4 camera."""
import asyncio
import hashlib
import hmac
import struct
import time

import pytest
from aioice import stun

from custom_components.tuya_camera.media import lan, runtime
from custom_components.tuya_camera.media.crypto import (
    authenticate,
    encrypt_raw,
    open_record,
    pack_signal,
    seal,
    unpack_signal,
    unpack_signal_bytes,
)
from custom_components.tuya_camera.media.kcp import KCP

KEY = b"0123456789abcdef"
ANSWER = b"ANSWERKEYanswer!"
SPS = bytes.fromhex("67640028acd940780227e5c044")


class Camera(asyncio.DatagramProtocol):
    """starts_on: the control type that starts video; read_with: key for client records."""

    def __init__(self, starts_on=None, read_with="answer", echo=False, replies=True, close_reason=None):
        self.starts_on, self.read_with, self.echo = starts_on, read_with, echo
        self.replies, self.close_reason = replies, close_reason
        self.seen, self.channels, self.peer, self.logged_in = [], {}, None, False

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        if data[4:8] == b"\x21\x12\xa4\x42":
            request = stun.parse_message(data)
            if request.message_class == stun.Class.REQUEST:
                self.transport.sendto(bytes(stun.Message(
                    stun.Method.BINDING, stun.Class.RESPONSE, request.transaction_id)), address)
            return
        self.peer = address
        assert hmac.compare_digest(authenticate(self.answer, data[:-20]), data[-20:])
        self.channel(0).input(data[:-20], int(time.monotonic() * 1000) & 0xFFFFFFFF)

    def channel(self, conv):
        if conv not in self.channels:
            self.channels[conv] = KCP(conv, lambda d: self.transport.sendto(
                d + authenticate(self.answer, d), self.peer), self.control)
        return self.channels[conv]

    def push(self, conv, plain):
        channel = self.channel(conv)
        channel.send(seal(self.answer, plain))
        channel.update(int(time.monotonic() * 1000) & 0xFFFFFFFF)

    def control(self, record):
        try:
            plain = open_record(self.answer if self.read_with == "answer" else self.offered, record)
        except ValueError:
            return
        if not plain.startswith(lan.CONTROL_MAGIC):
            return
        kind = struct.unpack_from("<I", plain, 4)[0]
        self.seen.append(kind)
        if kind == 1:
            token = hashlib.md5(b"media-pass||" + KEY).hexdigest().encode()
            self.logged_in = plain[40:72] == token
            if self.replies:
                # Echo the token on purpose: it must never reach the trace.
                self.push(0, lan.CONTROL_MAGIC + struct.pack("<II", 1, 0) + token)
        elif self.replies:
            self.push(0, lan.control_command(kind, 7, b"\x01\x02\x03\x04"))
        if self.logged_in and kind == self.starts_on:
            self.push(1, struct.pack("<I", 0x10003) + bytes(28) + bytes(8) + SPS)

    async def serve(self, reader, writer):
        async def frame(key):
            head = await reader.readexactly(16)
            return head + await reader.readexactly(struct.unpack_from("!I", head, 12)[0])
        try:
            _, nonce = unpack_signal_bytes(KEY, await frame(KEY))
            mine = b"fedcba9876543210"
            writer.write(pack_signal(KEY, 1, 4, mine + hmac.digest(KEY, nonce, hashlib.sha256), version="3.4"))
            await frame(KEY)
            session = encrypt_raw(KEY, bytes(a ^ b for a, b in zip(nonce, mine, strict=True)))
            while True:
                cmd, body = unpack_signal(session, await frame(session), version="3.4")
                if cmd != 32:
                    continue
                header, msg = body["header"], body["msg"]
                reply = {**header, "from": header["to"], "to": header["from"]}
                def say(kind, content):
                    writer.write(pack_signal(session, 2, 32, {"header": {**reply, "type": kind}, "msg": content},
                                             version="3.4"))
                if header["type"] == "offer":
                    self.offered = bytes.fromhex(lan.attribute(msg["sdp"], "aes-key"))
                    self.answer = self.offered if self.echo else ANSWER
                    say("answer", {"sdp": "a=ice-ufrag:abcd\r\na=ice-pwd:abcdefghijklmnopqrstuvwx\r\n"
                                          f"a=aes-key:{self.answer.hex()}\r\n"})
                    port = self.transport.get_extra_info("sockname")[1]
                    say("candidate", {"candidate": f"a=candidate:1 1 UDP 2130706431 127.0.0.1 {port} typ host"})
                    if self.close_reason is not None:
                        asyncio.get_running_loop().call_later(
                            1.3, lambda: say("disconnect", {"close_reason": self.close_reason}))
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


async def attempt(monkeypatch, camera, seconds, schema=()):
    monkeypatch.setattr(lan, "ESCALATION_DELAY", .3)
    loop = asyncio.get_running_loop()
    udp, _ = await loop.create_datagram_endpoint(lambda: camera, local_addr=("127.0.0.1", 0))
    server = await asyncio.start_server(camera.serve, "127.0.0.1", 0)
    monkeypatch.setattr(lan, "SIGNAL_PORT", server.sockets[0].getsockname()[1])
    local = {"host": "127.0.0.1", "version": "3.4", "local_key": KEY.decode(), "media_password": "media-pass",
             "schema": list(schema)}
    packets = []
    session = lan.LanSession({"camera_id": "cam", "local": local}, "uid", lambda *a: packets.append(a))
    try:
        await session.connect()
        await session.start()
        end = time.monotonic() + seconds
        while time.monotonic() < end and not session.stats["Video"]:
            await asyncio.sleep(.02)
    finally:
        await session.close()
        udp.close()
        server.close()
    return session, packets


async def test_working_camera_never_leaves_the_upstream_sequence(monkeypatch, socket_enabled):
    camera = Camera(starts_on=0x10003)
    session, packets = await attempt(monkeypatch, camera, 3)
    assert session.stats["Video"] and packets[0][1] == SPS
    assert session.trace["ended"] == "closed_here" and session.trace["until"] >= session.trace["since"]
    assert session.trace["stage"] == "standard"
    assert 6 not in camera.seen


async def test_extra_commands_start_video(monkeypatch, socket_enabled):
    session, _ = await attempt(monkeypatch, Camera(starts_on=6), 4)
    assert session.stats["Video"] and session.trace["stage"] == "extra_commands"


async def test_offer_key_starts_video(monkeypatch, socket_enabled):
    session, _ = await attempt(monkeypatch, Camera(starts_on=0x10003, read_with="offer"), 6)
    assert session.stats["Video"] and session.trace["stage"] == "offer_key"
    assert session.trace["keys_equal"] is False


async def test_control_replies_skip_offer_key_and_hide_the_token(monkeypatch, socket_enabled):
    session, _ = await attempt(monkeypatch, Camera(), 3)
    assert not session.stats["Video"] and session.trace["stage"] == "extra_commands"
    assert session.trace["replies"]
    text = str(session.trace)
    token = hashlib.md5(b"media-pass||" + KEY).hexdigest()
    for secret in (token, token[:8], token.encode().hex()[:16], KEY.decode(), "media-pass", ANSWER.hex()):
        assert secret not in text


async def test_echoed_key_skips_offer_key(monkeypatch, socket_enabled):
    session, _ = await attempt(monkeypatch, Camera(echo=True, replies=False), 3)
    assert session.trace["keys_equal"] is True and session.trace["stage"] == "extra_commands"


async def test_silent_camera_and_close_reason_are_recorded(monkeypatch, socket_enabled):
    session, _ = await attempt(monkeypatch, Camera(replies=False, close_reason=12), 4)
    assert session.trace["stage"] == "offer_key" and session.trace["camera_closed"] == 12
    assert session.trace["kcp"].get("0:ack") and not session.trace["replies"]


def test_pause_after_two_sessions_without_video(monkeypatch):
    data = {"application": "tuya_smart", "username": "test", "api_host": "a1.tuyaus.com", "sid": "sid",
            "ecode": "ecode", "phone_device_id": "phone", "cameras": [], "uid": "u"}
    media = runtime.MediaRuntime(None, data, lambda: None, lambda: None)
    def finished(video=0):
        session = lan.LanSession({"local": {"host": "127.0.0.1", "local_key": KEY.decode()}}, "u", lambda *_: None)
        session.phase, session.stats["Video"] = "media", video
        media.last_lan["cam"] = session
        return session
    media._check_pause("cam")
    finished()
    media._check_pause("cam")
    last = finished()
    for _ in range(3):
        with pytest.raises(runtime.MediaError):
            media._check_pause("cam")
    last.epoch -= runtime.DRY_SESSION_PAUSE + 1
    media._check_pause("cam")
    finished(video=5)
    media._check_pause("cam")
    finished()
    media._check_pause("cam")
