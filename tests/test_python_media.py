"""Actual AES/KCP -> Python RTSP -> FFmpeg media, with a synthetic camera."""
import asyncio
import hmac
import io
import os
import re
import struct
import time
from types import SimpleNamespace
from unittest.mock import patch

import av
import pytest
from aioice import stun
from homeassistant.components.stream.const import HLS_PROVIDER
from homeassistant.setup import async_setup_component

from custom_components.tuya_camera.camera import TuyaCamera
from custom_components.tuya_camera.lan import LocalCamera
from custom_components.tuya_camera.media import lan
from custom_components.tuya_camera.media.crypto import (
    authenticate,
    encrypt_raw,
    pack_signal,
    seal,
    unpack_signal,
    unpack_signal_bytes,
)
from custom_components.tuya_camera.media.kcp import KCP
from custom_components.tuya_camera.media.rtsp import MediaSource, RtspServer
from custom_components.tuya_camera.media.runtime import MediaRuntime
from custom_components.tuya_camera.transcoder import FfmpegRelay

from .test_media import inspect_hls_segment, inspect_webrtc

pytestmark = pytest.mark.media
KEY = b"0123456789abcdef"


class SyntheticCamera(asyncio.DatagramProtocol):
    def __init__(self, nals, *, version="3.3", audio_rtp_pt=None):
        self.nals = nals
        self.version = version
        self.audio_rtp_pt = audio_rtp_pt
        self.transport = self.writer = None
        self.peer = None
        self.key = b""
        self.channels = {}
        self.task = None
        self.values = {"1": True}
        self.tcp_connections = 0
        self.telemetry_requests = []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        self.peer = address
        if data[4:8] == b"\x21\x12\xa4\x42":
            request = stun.parse_message(data)
            if request.message_class == stun.Class.REQUEST:
                response = stun.Message(stun.Method.BINDING, stun.Class.RESPONSE, request.transaction_id)
                self.transport.sendto(bytes(response), address)
            return
        assert hmac.compare_digest(authenticate(self.key, data[:-20]), data[-20:])
        conv = struct.unpack_from("<I", data)[0]
        self.channel(conv).input(data[:-20], int(time.monotonic() * 1000) & 0xFFFFFFFF)

    def channel(self, conv):
        if conv not in self.channels:
            def output(data):
                self.transport.sendto(data + authenticate(self.key, data), self.peer)
            self.channels[conv] = KCP(conv, output, lambda _: None)
        return self.channels[conv]

    async def signaling(self, reader, writer):
        import hashlib

        self.tcp_connections += 1
        self.writer = writer
        self.channels = {}
        self.peer = None
        session_key = KEY
        try:
            if self.version == "3.4":
                head = await reader.readexactly(16)
                cmd, local_nonce = unpack_signal_bytes(
                    KEY, head + await reader.readexactly(struct.unpack_from("!I", head, 12)[0]), version="3.4",
                )
                assert cmd == 3 and len(local_nonce) == 16
                remote_nonce = b"fedcba9876543210"
                resp_payload = remote_nonce + hmac.digest(KEY, local_nonce, hashlib.sha256)
                writer.write(pack_signal(KEY, 1, 4, resp_payload, version="3.4"))
                await writer.drain()
                head = await reader.readexactly(16)
                cmd, finish = unpack_signal_bytes(
                    KEY, head + await reader.readexactly(struct.unpack_from("!I", head, 12)[0]), version="3.4",
                )
                assert cmd == 5 and hmac.compare_digest(finish, hmac.digest(KEY, remote_nonce, hashlib.sha256))
                session_key = encrypt_raw(KEY, bytes(a ^ b for a, b in zip(local_nonce, remote_nonce, strict=True)))
            while True:
                head = await reader.readexactly(16)
                cmd, body = unpack_signal(
                    session_key,
                    head + await reader.readexactly(struct.unpack_from("!I", head, 12)[0]),
                    version=self.version,
                )
                if cmd in (10, 16):
                    if getattr(self, "empty_ack", False):
                        writer.write(pack_signal(session_key, 0, 10, {}, version=self.version))
                    if getattr(self, "split_status", False):
                        writer.write(pack_signal(session_key, 0, 8, {"dps": {"142": 23}}, version=self.version))
                        await writer.drain()
                        await asyncio.sleep(.02)
                    writer.write(pack_signal(session_key, 1, 8, {"dps": self.values}, version=self.version))
                elif cmd == 18:
                    self.telemetry_requests.append(body["dpId"])
                    writer.write(pack_signal(session_key, 3, 8, {"dps": {"145": 73}}, version=self.version))
                elif cmd == 7:
                    assert body["uid"] == "account-user"
                    self.values.update(body["dps"])
                    writer.write(pack_signal(session_key, 2, 8, {"dps": self.values}, version=self.version))
                elif cmd == 13:
                    self.values.update(body["data"]["dps"])
                    writer.write(pack_signal(session_key, 2, 8, {"dps": self.values}, version=self.version))
                elif cmd == 32:
                    header, msg = body["header"], body["msg"]
                    reply = {**header, "from": header["to"], "to": header["from"]}
                    if header["type"] == "offer":
                        self.key = bytes.fromhex(lan.attribute(msg["sdp"], "aes-key"))
                        sdp = f"a=ice-ufrag:abcd\r\na=ice-pwd:abcdefghijklmnopqrstuvwx\r\na=aes-key:{self.key.hex()}\r\n"
                        writer.write(pack_signal(session_key, 2, 32, {
                            "header": {**reply, "type": "answer"}, "msg": {"sdp": sdp},
                        }, version=self.version))
                        port = self.transport.get_extra_info("sockname")[1]
                        writer.write(pack_signal(session_key, 3, 32, {"header": {**reply, "type": "candidate"}, "msg": {
                            "candidate": f"a=candidate:1 1 UDP 2130706431 127.0.0.1 {port} typ host",
                        }}, version=self.version))
                    elif header["type"] == "candidate":
                        self.channels = {}
                        self.peer = None
                        self.task = asyncio.create_task(self.media())
                    elif header["type"] == "disconnect" and self.task:
                        self.task.cancel()
                        await asyncio.gather(self.task, return_exceptions=True)
                        self.task = None
                await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            writer.close()

    async def media(self):
        # Wait for the client's first authenticated application datagram.
        while self.peer is None or not self.channels:
            await asyncio.sleep(.01)
        clock = index = 0
        while True:
            now = time.monotonic()
            if now >= clock:
                nal = self.nals[index % len(self.nals)]
                audio_payload = b"\xff" * 320 if self.audio_rtp_pt == 0 else bytes(320)
                for cmd, payload in [(0x10003, nal), (0x10005, audio_payload)]:
                    if cmd == 0x10005 and self.audio_rtp_pt is not None:
                        rtp_hdr = struct.pack("!BBHII", 0x80, self.audio_rtp_pt, index & 0xFFFF, index * 320, 11)
                        sub = struct.pack("<I", len(rtp_hdr) + len(payload)) + rtp_hdr
                    else:
                        sub = struct.pack("<II", index * 20, 0)
                    message = struct.pack("<I", cmd) + bytes(28) + sub + payload
                    self.channel(1).send(seal(self.key, message))
                index += 1
                clock = now + .02
            for channel in list(self.channels.values()):
                channel.update(int(now * 1000) & 0xFFFFFFFF)
            await asyncio.sleep(.01)


def inspect(url):
    seen = set()
    with av.open(url, timeout=(15, 10)) as container:
        for frame in container.decode():
            seen.add("video" if isinstance(frame, av.VideoFrame) else "audio")
            if len(seen) == 2:
                return seen
    return seen


async def snapshot_after_interrupted_close(source, relay):
    """Interrupt a real LAN session after socket closure, then request a fresh JPEG."""
    lease = await source.acquire()
    session = source.session
    writer = session.writer
    original = writer.wait_closed
    closing = asyncio.Event()
    attempts = 0

    async def wait_closed():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            closing.set()
            await asyncio.Future()
        await original()

    with patch.object(writer, "wait_closed", side_effect=wait_closed):
        release = asyncio.create_task(source.release(lease))
        try:
            await asyncio.wait_for(closing.wait(), 3)
            release.cancel()
            with pytest.raises(asyncio.CancelledError):
                await release
            assert session.transport is None
            assert not source.consumers
            jpeg = await relay.snapshot()
            assert attempts == 2
            assert session.writer is None
            assert not session.tasks
            assert session.failed.is_set()
            return jpeg
        finally:
            release.cancel()
            await asyncio.gather(release, return_exceptions=True)


@pytest.mark.parametrize("interrupted_release", [False, True])
async def test_synthetic_lan_camera_through_python_rtsp_and_ffmpeg(
    tmp_path, monkeypatch, socket_enabled, interrupted_release,
):
    ffmpeg = os.environ.get("TEST_FFMPEG_BINARY")
    if not ffmpeg:
        pytest.skip("Set TEST_FFMPEG_BINARY for actual media validation")
    process = await asyncio.create_subprocess_exec(ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc2=size=320x240:rate=10", "-t", "2", "-c:v", "libx264", "-preset", "ultrafast",
        "-tune", "zerolatency", "-g", "10", "-f", "h264", "pipe:1", stdout=asyncio.subprocess.PIPE)
    raw, _ = await process.communicate()
    assert process.returncode == 0
    nals = [part for part in re.split(b"\x00\x00\x00?\x01", raw) if part]
    camera = SyntheticCamera(nals)
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: camera, local_addr=("127.0.0.1", 0))
    signaling = await asyncio.start_server(camera.signaling, "127.0.0.1", 0)
    monkeypatch.setattr(lan, "SIGNAL_PORT", signaling.sockets[0].getsockname()[1])
    config = {"camera_id": "synthetic", "local": {"host": "127.0.0.1", "version": "3.3", "local_key": KEY.decode(),
               "media_password": "synthetic-password", "schema": [{"id": 1, "property": {"type": "bool"}}]}}
    sessions = []
    async def factory(packet):
        session = lan.LanSession(config, "account-user", packet)
        sessions.append(session)
        try:
            await session.connect()
            await session.start()
            return session
        except BaseException:
            await session.close()
            raise
    source = MediaSource(factory, lambda: None)
    server = RtspServer({"/camera": source})
    await server.start()
    relay = FfmpegRelay(ffmpeg, lambda: f"rtsp://127.0.0.1:{server.port}/camera", lambda: False)
    await relay.start()
    try:
        jpeg = (await snapshot_after_interrupted_close(source, relay)
                if interrupted_release else await relay.snapshot())
        assert jpeg
        assert jpeg.startswith(b"\xff\xd8")
        with av.open(io.BytesIO(jpeg)) as picture:
            frame = next(picture.decode(video=0))
            assert (frame.width, frame.height) == (320, 240)
        assert await asyncio.to_thread(inspect, relay.url) == {"video", "audio"}
        # Exercise the DP socket while the media consumer keeps the camera active.
        ready = asyncio.Event()
        control = asyncio.create_task(relay.control_session(ready.set))
        try:
            await asyncio.wait_for(ready.wait(), 15)
            session = source.session
            assert session is not None
            await session.set_dp("1", False)
            async with asyncio.timeout(3):
                while session.values.get("1") is not False:
                    await asyncio.sleep(.01)
            assert session.stats["Video"] > 5
            assert session.stats["Audio"] > 5
        finally:
            control.cancel()
            await asyncio.gather(control, return_exceptions=True)
    finally:
        await relay.stop()
        await server.stop()
        signaling.close()
        await signaling.wait_closed()
        transport.close()
    assert all(not s.tasks and s.writer is None and s.transport is None for s in sessions)
    assert not server.tasks
    assert source.session is None


async def inspect_shared_playback(hass, entity, runtime, ffmpeg, tmp_path, codec):
    """Keep HA's HLS reader active while a second consumer negotiates native G.711."""
    assert await async_setup_component(hass, "stream", {})
    assert await async_setup_component(hass, "camera", {})
    entity.hass = hass
    entity.entity_id = "camera.synthetic34"
    stream = await entity.async_create_stream()
    assert stream is not None
    output = stream.add_provider(HLS_PROVIDER)
    try:
        await stream.start()
        async with asyncio.timeout(35):
            while not output.get_segments():
                await asyncio.sleep(.05)
        session = runtime.media["synthetic34"].session
        assert session is not None
        url = await entity.stream_source()
        assert url == await runtime.direct_url("synthetic34")
        assert url != runtime.source_url("synthetic34")
        before = output.last_sequence
        await inspect_webrtc(url, ffmpeg, tmp_path, codec)
        # Require a whole new segment even if HLS advanced during the probe.
        after = max(before, output.last_sequence)
        async with asyncio.timeout(35):
            while True:
                fresh = next((s for s in output.get_segments() if s.sequence > after and s.complete), None)
                if fresh:
                    break
                await asyncio.sleep(.05)
        await asyncio.to_thread(inspect_hls_segment, fresh)
        assert runtime.media["synthetic34"].session is session
    finally:
        await stream.remove_provider(output)
        await stream.stop()


@pytest.mark.parametrize("battery, cold, version, audio_pt", [
    (False, False, "3.4", 0), (False, False, "3.4", 8), (True, False, "3.4", 0),
    (True, True, "3.4", 0), (True, True, "3.3", 0),
])
async def test_synthetic_camera_shared_socket_and_snapshot_telemetry(
    monkeypatch, socket_enabled, battery, cold, version, audio_pt, hass, tmp_path,
):
    ffmpeg = os.environ.get("TEST_FFMPEG_BINARY")
    if not ffmpeg:
        pytest.skip("Set TEST_FFMPEG_BINARY for actual media validation")
    process = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc2=size=320x240:rate=10", "-t", "2", "-c:v", "libx264", "-preset", "ultrafast",
        "-tune", "zerolatency", "-g", "10", "-f", "h264", "pipe:1", stdout=asyncio.subprocess.PIPE,
    )
    raw, _ = await process.communicate()
    assert process.returncode == 0
    nals = [part for part in re.split(b"\x00\x00\x00?\x01", raw) if part]
    camera = SyntheticCamera(nals, version=version, audio_rtp_pt=audio_pt)
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: camera, local_addr=("127.0.0.1", 0))
    signaling_server = await asyncio.start_server(camera.signaling, "127.0.0.1", 0)
    monkeypatch.setattr(lan, "SIGNAL_PORT", signaling_server.sockets[0].getsockname()[1])
    data = {
        "application": "tuya_smart", "username": "u", "api_host": "a1.tuyaus.com",
        "sid": "s", "ecode": "e", "uid": "account-user", "partner_identity": "p", "phone_device_id": "d",
        "cameras": [{
            "camera_id": "synthetic34",
            "camera_name": "Synthetic 3.4",
            "local": {
                "host": "127.0.0.1", "version": version, "local_key": KEY.decode(),
                "media_password": "synthetic-password",
                "schema": [{"id": 1, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}}],
            },
        }],
    }
    lease = None
    if battery:
        data["cameras"][0]["local"]["schema"].append({
            "id": 145, "code": "wireless_electricity", "mode": "ro",
            "property": {"type": "value", "min": 0, "max": 100},
        })
    runtime = MediaRuntime(None, data, lambda: None, lambda: None)
    runtime.account.call = lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("offline LAN must not call cloud"))
    await runtime.start()
    camera.empty_ack = battery and version == "3.3"
    relay = FfmpegRelay(ffmpeg, lambda: runtime.source_url("synthetic34"), lambda: False,
                        fast_snapshot=camera.empty_ack)
    await relay.start()
    try:
        if cold:
            local = LocalCamera(hass, "entry", data["cameras"][0])
            local.observed_at["wireless_electricity"] = "old"
            runtime.telemetry_handlers["synthetic34"] = local.media_telemetry
            jpeg = await relay.snapshot()
            assert jpeg
            assert jpeg.startswith(b"\xff\xd8")
            if version == "3.3":
                # Only push after FFmpeg returned the JPEG. A synchronous wait would time out.
                source = runtime.media["synthetic34"]
                assert source.session is not None
                assert local.observed_at["wireless_electricity"] == "old"
                camera.writer.write(pack_signal(KEY, 5, 8, {"dps": {"145": 73}}))
                await camera.writer.drain()
                async with asyncio.timeout(1):
                    while source.session is not None:
                        await asyncio.sleep(.01)
            assert local.values == {"basic_indicator": True, "wireless_electricity": 73}
            assert local.observed_at["wireless_electricity"] != "old"
            assert camera.telemetry_requests == ([[145]] if version == "3.4" else [])
            assert camera.tcp_connections == 1
            assert not local._window_open()
            return
        if battery:
            ready = asyncio.Event()
            lease = asyncio.create_task(runtime.battery_control(data["cameras"][0], lambda _: None, ready.set))
            await asyncio.wait_for(ready.wait(), 5)
            assert not runtime.command_signalings["synthetic34"].initial_report.is_set()
            assert not runtime.media["synthetic34"].lock.locked()
        assert await runtime.local_request("synthetic34", "status") == {"dps": {"1": True}}
        assert camera.tcp_connections == 1
        # Video session 1: snapshot over the SAME TCP 6668 connection.
        jpeg = await relay.snapshot()
        assert jpeg and jpeg.startswith(b"\xff\xd8")
        assert camera.tcp_connections == 1
        # Video session 2: H.264 + G.711 audio over the same TCP 6668 connection.
        assert await asyncio.to_thread(inspect, relay.url) == {"video", "audio"}
        assert camera.tcp_connections == 1
        assert not camera.telemetry_requests
        codec = "PCMU" if audio_pt == 0 else "PCMA"
        assert runtime.sources["synthetic34"]["audio_codec"] == f"{codec}/8000/1"
        entry = SimpleNamespace(runtime_data=SimpleNamespace(media=runtime, relays={"synthetic34": relay}))
        entity = TuyaCamera(entry, data["cameras"][0])
        if battery:
            assert await entity.stream_source() == relay.url
        else:
            await inspect_shared_playback(hass, entity, runtime, ffmpeg, tmp_path, codec)
        # DP write via protocol 3.4 CONTROL_NEW (cmd=13) over the shared socket.
        await runtime.local_request("synthetic34", "set", index="1", value=False)
        report = await runtime.local_request("synthetic34", "receive")
        assert report == {"dps": {"1": False}}
        assert camera.tcp_connections == 1
    finally:
        if lease:
            lease.cancel()
            await asyncio.gather(lease, return_exceptions=True)
        await relay.stop()
        await runtime.stop()
        signaling_server.close()
        await signaling_server.wait_closed()
        transport.close()
    assert not runtime.signalings


async def test_idle_legacy_wired_status_and_control(monkeypatch, socket_enabled):
    camera = SyntheticCamera([])
    camera.split_status = True
    server = await asyncio.start_server(camera.signaling, "127.0.0.1", 0)
    monkeypatch.setattr(lan, "SIGNAL_PORT", server.sockets[0].getsockname()[1])
    data = {
        "application": "tuya_smart", "username": "u", "api_host": "a1.tuyaus.com",
        "sid": "s", "ecode": "e", "uid": "account-user", "partner_identity": "p", "phone_device_id": "d",
        "cameras": [{"camera_id": "legacy", "local": {
            "host": "127.0.0.1", "version": "3.3", "local_key": KEY.decode(), "media_password": "synthetic",
            "schema": [{"id": 1, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
                       {"id": 142, "code": "sensor_temperature", "mode": "ro", "property": {"type": "value"}}],
        }}],
    }
    runtime = MediaRuntime(None, data, lambda: None, lambda: None)
    async with server:
        await runtime.start()
        try:
            assert await runtime.local_request("legacy", "status") == {"dps": {"142": 23, "1": True}}
            assert await runtime.local_request("legacy", "set", index="1", value=False) == {"dps": {"1": False}}
            assert await runtime.local_request("legacy", "refresh") == {"dps": {"142": 23, "1": False}}
            assert camera.tcp_connections == 3
            assert runtime.media["legacy"].session is None
            assert not runtime.signalings
        finally:
            await runtime.stop()
