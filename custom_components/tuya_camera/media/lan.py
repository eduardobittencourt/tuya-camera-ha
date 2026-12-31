"""Async protocol 3.3/3.4 signaling and camera-only AES/KCP reception."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import secrets
import socket
import string
import struct
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from aioice import stun

from ..lan import valid_scalar
from .crypto import (
    authenticate,
    encrypt_raw,
    open_media_packet,
    open_record,
    pack_signal,
    seal,
    unpack_signal,
    unpack_signal_bytes,
)
from .kcp import KCP

SIGNAL_PORT = 6668
SIGNAL_WRITE_TIMEOUT = 5.0
SIGNAL_CLOSE_TIMEOUT = 2.0
SUPPORTED_LAN_VERSIONS = ("3.3", "3.4")
EVENT_CODES = ("movement_detect_pic", "decibel_upload", "baby_cry_upload")

STARTUP = (
    "7856341200000000000000000a0000000400000000000100",
    "785634120200000000000000020000000400000000000000",
    "78563412040001000000000009000000080000000000000002000000",
    "78563412030001000000000006000000080000000000000000000000",
    "78563412050001000000000006000400080000000000000004000000",
)
CONTROL_MAGIC = b"\x78\x56\x34\x12"


def control_command(kind: int, sub_command: int, payload: bytes) -> bytes:
    """Build one little-endian control message for conversation 0."""
    return struct.pack("<IIIII", 0x12345678, kind, 0, sub_command, len(payload)) + payload


# Sent only when STARTUP brings no video. Other open clients send these to other
# models: tuya-lan (type 6, HD clarity) and tuya-ipc-p2p-sdk (capabilities).
EXTRA_STARTUP = (
    control_command(6, 5, bytes(4)),
    control_command(0, 0x15, b'{"cmd":"capability_exchange_req","protocol_version":1,'
                             b'"data":{"capabilities":{"opus_encode":0,"opus_decode":0}}}\x00'),
    control_command(0x10004, 9, struct.pack("<II", 0, 4)),
    control_command(0x10003, 6, bytes(8)),
)
ESCALATION_DELAY = 3.0
MAX_TRACE = 24


def random_ascii(length: int) -> str:
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(length))


def attribute(sdp: str, key: str) -> str:
    return next((line[len(key) + 3:] for line in sdp.splitlines() if line.startswith(f"a={key}:")), "")


def resolve_host(local: dict) -> str:
    """Follow an exact MAC in the local neighbor table after a DHCP change."""
    mac = local.get("mac", "").lower().replace("-", ":")
    if mac:
        with suppress(OSError):
            for line in Path("/proc/net/arp").read_text().splitlines():
                fields = line.split()
                if len(fields) >= 4 and fields[3].lower().replace("-", ":") == mac:
                    with suppress(ValueError):
                        if ipaddress.IPv4Address(fields[0]).is_private:
                            return fields[0]
    return local["host"]


class LanSignaling:
    """Single TCP 6668 connection carrying Tuya 3.3/3.4 signaling and DP traffic."""

    def __init__(self, camera: dict, uid: str) -> None:
        self.camera, self.uid = camera, uid
        self.local = camera["local"]
        self.host = self.local["host"]
        self.key = self.local["local_key"].encode("latin1")
        version = str(self.local.get("version") or "3.3")
        self.version = version if version in SUPPORTED_LAN_VERSIONS else "3.3"
        self.session_key = self.key
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.tasks: set[asyncio.Task] = set()
        self.signals: asyncio.Queue = asyncio.Queue(64)
        self.reports: asyncio.Queue = asyncio.Queue(64)
        self.values: dict = {}
        self.seq = 0
        self.failed = asyncio.Event()
        self.initial_report = asyncio.Event()
        self.battery_received = asyncio.Event()
        self.on_battery: Callable[[dict], None] | None = None
        self.battery = next((dp for dp in self.local.get("schema", [])
                             if dp.get("code") == "wireless_electricity"), None)
        self.usable_report = asyncio.Event()
        self._initial_status_seen = False
        self.dp_replies = 0
        self.dp_reply_event = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._io_started = False

    def task(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.failed.set()
            self.dp_reply_event.set()
            if not self.signals.full():
                self.signals.put_nowait(None)

    async def connect(self) -> None:
        if not ipaddress.IPv4Address(self.host).is_private or len(self.key) != 16:
            raise ValueError("Invalid LAN endpoint")
        self.reader, self.writer = await asyncio.wait_for(asyncio.open_connection(self.host, SIGNAL_PORT), 1)
        if self.version == "3.4":
            await self._negotiate_34()

    async def _read_raw_frame(self) -> bytes:
        head = await self.reader.readexactly(16)
        length = struct.unpack_from("!I", head, 12)[0]
        minimum = 36 if self.version == "3.4" else 8
        if not minimum <= length <= 1024 * 1024:
            raise ValueError("Invalid LAN frame size")
        return head + await self.reader.readexactly(length)

    async def _negotiate_34(self) -> None:
        """Perform Tuya 3.4 session-key negotiation using the device local key."""
        self.session_key = self.key
        local_nonce = secrets.token_bytes(16)
        await self.send(3, local_nonce)
        async with asyncio.timeout(5):
            frame = await self._read_raw_frame()
        cmd, plain = unpack_signal_bytes(self.key, frame, version="3.4")
        if cmd != 4 or len(plain) < 48:
            raise ConnectionError("Invalid protocol 3.4 handshake response")
        expected = hmac.digest(self.key, local_nonce, hashlib.sha256)
        if not hmac.compare_digest(expected, plain[16:48]):
            raise ConnectionError("Protocol 3.4 handshake authentication failed")
        remote_nonce = plain[:16]
        await self.send(5, hmac.digest(self.key, remote_nonce, hashlib.sha256))
        xored = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce, strict=True))
        self.session_key = encrypt_raw(self.key, xored)

    async def start_io(self) -> None:
        if self._io_started:
            return
        self._io_started = True
        self.task(self._read_signals())
        self.task(self._heartbeat())
        await self.query_dps()

    async def request_missing_telemetry(self) -> None:
        """Ask once before the media offer, never during playback."""
        schema = self.local.get("schema", [])
        # Battery IPCs on 3.3 can drop the media offer after UPDATEDPS.
        if self.version != "3.4" or not any(dp.get("code") == "wireless_electricity" for dp in schema):
            return
        # A later command may adopt this socket. A delayed refresh of a writable
        # setting would be indistinguishable from its write confirmation.
        missing = [
            int(dp["id"]) for dp in schema
            if dp.get("mode") in ("ro", "r") and str(dp["id"]) not in self.values
            and dp.get("property", {}).get("type") in ("bool", "enum", "value")
            and dp.get("code") not in EVENT_CODES
        ]
        if missing:
            await self.send(18, {"dpId": missing})

    async def query_dps(self) -> None:
        if self.version == "3.4":
            await self.send(16, {})
        else:
            cid = self.camera["camera_id"]
            await self.send(10, {"gwId": cid, "devId": cid})

    async def send(self, cmd: int, body: dict | bytes | None = None) -> None:
        try:
            async with asyncio.timeout(SIGNAL_WRITE_TIMEOUT):
                async with self._send_lock:
                    if self.writer is None or self.failed.is_set():
                        raise ConnectionError("LAN signaling inactive")
                    self.seq = (self.seq + 1) & 0xFFFFFFFF
                    self.writer.write(pack_signal(self.session_key, self.seq, cmd, body, version=self.version))
                    await self.writer.drain()
        except (OSError, TimeoutError):
            self.failed.set()
            if self.writer is not None and self.writer.transport is not None:
                self.writer.transport.abort()
            raise

    async def _read_signals(self) -> None:
        scalar_ids = {
            str(dp["id"]) for dp in self.local.get("schema", [])
            if dp.get("property", {}).get("type") in ("bool", "enum", "value")
        }
        event_ids = {
            str(dp["id"]) for dp in self.local.get("schema", [])
            if dp.get("code") in EVENT_CODES
        }
        while True:
            frame = await self._read_raw_frame()
            cmd, body = unpack_signal(self.session_key, frame, version=self.version)
            if cmd == 32:
                if body and not self.signals.full():
                    self.signals.put_nowait(body)
                continue
            has_dps = isinstance(body, dict) and (
                "dps" in body or (isinstance(body.get("data"), dict) and "dps" in body["data"])
            )
            if has_dps:
                self.dp_replies += 1
                self.dp_reply_event.set()
            values = body.get("dps") or body.get("data", {}).get("dps") or {}
            # A sleeping 3.3 IPC can acknowledge DP_QUERY before it starts
            # pushing telemetry. Allow the offer without marking any value fresh.
            if cmd == 10 and self.version == "3.3" and self.battery and not values:
                self.initial_report.set()
            safe = {}
            for key, value in values.items():
                key_str = str(key)
                if key_str in scalar_ids and (
                    type(value) in (bool, int, float) or (isinstance(value, str) and len(value) <= 256)
                ):
                    safe[key_str] = value
                elif key_str in event_ids and isinstance(value, (str, bytes)) and value:
                    # Never retain raw alarm payloads/URLs; forward only a content fingerprint.
                    raw = value.encode() if isinstance(value, str) else value
                    safe[key_str] = hashlib.sha256(raw).hexdigest()
            if safe:
                is_status_reply = cmd in (10, 16)
                is_initial = is_status_reply and not self._initial_status_seen
                if is_initial:
                    self._initial_status_seen = True
                self.values.update(safe)
                if self.battery:
                    index = str(self.battery["id"])
                    if index in safe and valid_scalar(self.battery, safe[index]):
                        if self.on_battery and not self.battery_received.is_set():
                            self.on_battery({index: safe[index]})
                        self.battery_received.set()
                self.usable_report.set()
                if is_status_reply:
                    self.initial_report.set()
                if self.reports.full():
                    self.reports.get_nowait()
                # Freeze the baseline before subsequent pushes update values.
                self.reports.put_nowait((dict(self.values) if is_initial else safe, is_initial))

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(7)
            await self.send(9)

    async def set_dp(self, index: str, value) -> None:
        allowed = {
            str(dp["id"]) for dp in self.local.get("schema", [])
            if dp.get("property", {}).get("type") in ("bool", "enum", "value")
        }
        if index not in allowed or not (
            type(value) in (bool, int, float) or (isinstance(value, str) and len(value) <= 256)
        ):
            raise ValueError("Invalid local command")
        preserved: list = []
        while not self.reports.empty():
            item = self.reports.get_nowait()
            report, is_initial = item if isinstance(item, tuple) else (item, None)
            if isinstance(report, dict):
                remaining = {key: val for key, val in report.items() if key != index}
                if remaining:
                    preserved.append((remaining, is_initial) if is_initial is not None else remaining)
        for report in preserved:
            if not self.reports.full():
                self.reports.put_nowait(report)
        if self.version == "3.4":
            await self.send(13, {"protocol": 5, "t": int(time.time()), "data": {"dps": {index: value}}})
        else:
            await self.send(7, {
                "devId": self.camera["camera_id"], "uid": self.uid,
                "t": str(int(time.time())), "dps": {index: value},
            })

    async def close(self) -> None:
        self.failed.set()
        self.dp_reply_event.set()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.writer is not None:
            writer = self.writer
            writer.close()
            try:
                async with asyncio.timeout(SIGNAL_CLOSE_TIMEOUT):
                    await writer.wait_closed()
            except (OSError, asyncio.CancelledError) as err:
                # A previous reader can cancel StreamWriter's shared close waiter.
                # Propagate cancellation of this task, but finish a later cleanup retry.
                if isinstance(err, asyncio.CancelledError) and asyncio.current_task().cancelling():
                    raise
                if writer.transport is not None:
                    writer.transport.abort()
            self.writer = None
        if not self.signals.full():
            self.signals.put_nowait(None)


class LanSession(asyncio.DatagramProtocol):
    """One owner for UDP/KCP media, optionally reusing a persistent TCP signaling link."""

    def __init__(
        self,
        camera: dict,
        uid: str,
        packet: Callable[[str, bytes, int, bool], None],
        signaling: LanSignaling | None = None,
        on_audio_codec: Callable[[str], None] | None = None,
    ):
        self.camera, self.uid, self.packet = camera, uid, packet
        self.local = camera["local"]
        self.host = self.local["host"]
        self.key = self.local["local_key"].encode("latin1")
        self._owns_signaling = signaling is None
        self.signaling = signaling or LanSignaling(camera, uid)
        self._on_audio_codec = on_audio_codec
        self.transport: asyncio.DatagramTransport | None = None
        self.peer: tuple[str, int] | None = None
        self.ufrag, self.password = random_ascii(4), random_ascii(24)
        self.aes_key = b""
        self.offered_key = b""
        self.trace: dict = {"since": datetime.now(UTC).strftime("%H:%M:%S"), "stage": "not_started",
                            "keys_equal": None, "replies": [], "kcp": {}, "media_commands": {}, "nal_types": {}, "opened_with": {}, "camera_closed": None}
        self.tasks: set[asyncio.Task] = set()
        self.channels: dict[int, KCP] = {}
        self.peers: dict[int, tuple[str, int]] = {}
        self.phase = "lan_connect"
        self.failed = asyncio.Event()
        self.ice = asyncio.Event()
        self.checks: set[bytes] = set()
        self.stats = {"Datagrams": 0, "Accepted": 0, "BadMAC": 0, "Video": 0, "Audio": 0, "Malformed": 0}
        configured_audio = self.local.get("audio_codec")
        self.audio_codec = configured_audio if isinstance(configured_audio, str) and configured_audio else "L16/8000/1"
        self._audio_seen = asyncio.Event()
        if configured_audio:
            self._audio_seen.set()
        self._video_params = asyncio.Event()
        self._seen_params: set[int] = set()
        self._session_header: dict | None = None
        self.video_time = self.audio_time = 0
        self._video_last_ms: int | None = None
        self._video_last_monotonic: float | None = None
        self.picture_ended = True
        self.epoch = time.monotonic()
        self.last_video = self.epoch

    def set_command_lease(self, active: bool) -> None:
        """Transfer battery socket ownership under the media source lock."""
        self._owns_signaling = not active

    @property
    def writer(self) -> asyncio.StreamWriter | None:
        return self.signaling.writer

    @property
    def signals(self) -> asyncio.Queue:
        return self.signaling.signals

    @property
    def reports(self) -> asyncio.Queue:
        return self.signaling.reports

    @property
    def values(self) -> dict:
        return self.signaling.values

    @values.setter
    def values(self, value: dict) -> None:
        self.signaling.values = value

    def task(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            # Our own fixed texts or the error type; nothing from the device.
            err = task.exception()
            self.trace.setdefault("ended", str(err) if type(err) is TimeoutError else type(err).__name__)
            self.failed.set()
            if not self.signals.full():
                self.signals.put_nowait(None)

    async def _watch_signaling(self) -> None:
        await self.signaling.failed.wait()
        self.trace.setdefault("ended", "signaling_lost")
        self.failed.set()

    async def connect(self) -> None:
        if self.signaling.writer is None:
            await self.signaling.connect()

    async def start(self) -> None:
        if self._owns_signaling:
            await self.signaling.start_io()
            # Only a newly owned socket needs startup telemetry.
            with suppress(TimeoutError):
                await asyncio.wait_for(self.signaling.initial_report.wait(), 1)
            await self.signaling.request_missing_telemetry()
        elif self.signaling.failed.is_set():
            raise ConnectionError("LAN signaling inactive")
        else:
            while not self.signaling.signals.empty():
                self.signaling.signals.get_nowait()
        self.task(self._watch_signaling())
        self.phase = "offer"
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=("0.0.0.0", 0))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((self.host, SIGNAL_PORT))
            address = probe.getsockname()[0]
        port = self.transport.get_extra_info("sockname")[1]
        device_id = self.camera["camera_id"]
        session = f"{device_id}{int(time.time())}{random_ascii(8)}"
        header = {
            "from": self.uid, "to": device_id, "moto_id": "", "path": "lan", "is_pre": 0,
            "p2p_skill": 1635, "security_level": 3, "sessionid": session,
            "trace_id": f"{str(uuid.uuid4()).upper()}_{device_id}_{int(time.time()) * 1000}",
        }
        self._session_header = header
        offered_key = self.offered_key = random_ascii(16).encode()
        sdp = "\r\n".join((
            "v=0", f"o=- {int(time.time())} 1 IN IP4 127.0.0.1", "s=-", "t=0 0",
            "a=group:BUNDLE imm0", f"a=msid-semantic: WMS {session}",
            "m=application 9 imm 6001", "c=IN IP4 0.0.0.0", "a=rtcp:9 IN IP4 0.0.0.0",
            f"a=ice-ufrag:{self.ufrag}", f"a=ice-pwd:{self.password}", "a=ice-options:trickle",
            f"a=aes-key:{offered_key.hex()}", "a=mid:imm0", "a=rtpmap:6001 AES/KCP 330",
            f"a=ssrc:0 cname:{self.uid}", "",
        ))
        await self.signaling.send(32, {"header": {**header, "type": "offer"}, "msg": {
            "sdp": sdp, "preconnect": True, "token": [{"urls": "stun:192.0.2.1:3478"}],
        }})
        candidate = f"a=candidate:1 1 UDP 2130706431 {address} {port} typ host\r\n"
        await self.signaling.send(32, {"header": {**header, "type": "candidate"}, "msg": {
            "candidate": candidate, "token": [],
        }})
        self.phase = "answer"
        remote_user = remote_password = ""
        async with asyncio.timeout(20):
            while not (self.peer and len(self.aes_key) == 16 and remote_user and remote_password):
                frame = await self.signaling.signals.get()
                if frame is None:
                    raise ConnectionError("LAN signaling closed")
                h, msg = frame.get("header", {}), frame.get("msg", {})
                if (h.get("sessionid"), h.get("path"), h.get("from"), h.get("to")) != (
                    session, "lan", device_id, self.uid
                ):
                    continue
                if h.get("type") == "answer":
                    remote_user = attribute(msg.get("sdp", ""), "ice-ufrag")
                    remote_password = attribute(msg.get("sdp", ""), "ice-pwd")
                    self.aes_key = bytes.fromhex(attribute(msg.get("sdp", ""), "aes-key"))
                elif h.get("type") == "candidate":
                    parts = msg.get("candidate", "").strip().removeprefix("a=").split()
                    if len(parts) >= 8 and parts[2].upper() == "UDP" and parts[4] == self.host and 0 < int(parts[5]) < 65536:
                        self.peer = self.host, int(parts[5])
                elif h.get("type") == "disconnect":
                    raise ConnectionError("Camera refused LAN session")
        self.trace["keys_equal"] = self.offered_key == self.aes_key
        self.phase = "ice"
        async with asyncio.timeout(20):
            while not self.ice.is_set():
                request = stun.Message(stun.Method.BINDING, stun.Class.REQUEST, attributes={
                    "USERNAME": f"{remote_user}:{self.ufrag}", "PRIORITY": 2130706431,
                    "ICE-CONTROLLED": secrets.randbits(64),
                })
                request.add_message_integrity(remote_password.encode())
                self.checks.add(request.transaction_id)
                self.transport.sendto(bytes(request), self.peer)
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.ice.wait(), .2)
        self.phase = "media_login"
        channel = self._channel(0)
        self.task(self._tick())
        self.task(self._watch_disconnect(session))
        # Firmware login token, not a password-storage hash; the camera requires MD5.
        token = hashlib.md5((self.local["media_password"] + "||" + self.local["local_key"]).encode()).hexdigest()
        login = struct.pack("<II", 0x12345678, 1) + b"admin".ljust(32, b"\0") + token.encode().ljust(32, b"\0") + bytes(32)
        step_delay = .12 if self._owns_signaling else .03
        self.trace["stage"] = "standard"
        for message in [login, *(bytes.fromhex(raw) for raw in STARTUP)]:
            channel.send(seal(self.aes_key, message))
            await asyncio.sleep(step_delay)
        # Wait briefly for H.264 SPS/PPS (and initial audio codec if unknown) so RTSP DESCRIBE has complete SDP.
        with suppress(TimeoutError):
            await asyncio.wait_for(self._video_params.wait(), .5)
        if not self._audio_seen.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(self._audio_seen.wait(), .5)
        self.phase = "media"
        if not self.stats["Video"]:
            self.task(self._escalate(login, step_delay))

    async def _send_control(self, key: bytes, messages, delay: float) -> None:
        for message in messages:
            self._channel(0).send(seal(key, message))
            await asyncio.sleep(delay)

    async def _escalate(self, login: bytes, delay: float) -> None:
        """Try the known start variants inside this one session, stopping at the first video."""
        await asyncio.sleep(ESCALATION_DELAY)
        if self.stats["Video"]:
            return
        self.trace["stage"] = "extra_commands"
        await self._send_control(self.aes_key, EXTRA_STARTUP, delay)
        await asyncio.sleep(ESCALATION_DELAY)
        # A control reply proves the camera reads our records, so the key is not the problem.
        if self.stats["Video"] or self.trace["replies"] or self.offered_key == self.aes_key:
            return
        self.trace["stage"] = "offer_key"
        startup = [login, *(bytes.fromhex(raw) for raw in STARTUP), *EXTRA_STARTUP]
        await self._send_control(self.offered_key, startup, delay)

    async def _watch_disconnect(self, session: str) -> None:
        """Note why the camera closes a running session; upstream leaves these frames unread."""
        while True:
            frame = await self.signals.get()
            if frame is None:
                return
            header, msg = frame.get("header", {}), frame.get("msg", {})
            if header.get("sessionid") == session and header.get("type") == "disconnect":
                reason = msg.get("close_reason") if isinstance(msg, dict) else None
                self.trace["camera_closed"] = reason if isinstance(reason, int) else "unknown"

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if addr[0] != self.host:
            return
        self.stats["Datagrams"] += 1
        try:
            if len(data) >= 20 and data[4:8] == b"\x21\x12\xa4\x42":
                msg = stun.parse_message(data)
                if msg.message_class == stun.Class.REQUEST:
                    response = stun.Message(
                        stun.Method.BINDING, stun.Class.RESPONSE,
                        transaction_id=msg.transaction_id, attributes={"XOR-MAPPED-ADDRESS": addr},
                    )
                    response.add_message_integrity(self.password.encode())
                    self.transport.sendto(bytes(response), addr)
                elif msg.message_class == stun.Class.RESPONSE and addr == self.peer and msg.transaction_id in self.checks:
                    # This firmware omits integrity on success; correlate the exact check and peer.
                    self.ice.set()
                return
            if not self.aes_key or len(data) < 44:
                return
            body = data[:-20]
            if not hmac.compare_digest(authenticate(self.aes_key, body), data[-20:]):
                self.stats["BadMAC"] += 1
                return
            self.stats["Accepted"] += 1
            while body:
                if len(body) < 24:
                    raise ValueError("Truncated KCP batch")
                conv = struct.unpack_from("<I", body)[0]
                size = 24 + struct.unpack_from("<I", body, 20)[0]
                if size > len(body):
                    raise ValueError("Invalid KCP batch length")
                channel = self._channel(conv)
                self.peers[conv] = addr
                self._count("kcp", f"{conv}:{ {81: 'data', 82: 'ack'}.get(body[4], 'window') }")
                channel.input(body[:size], int(time.monotonic() * 1000) & 0xFFFFFFFF)
                body = body[size:]
        except (ValueError, BufferError, struct.error):
            self.stats["Malformed"] += 1

    def _channel(self, conv: int) -> KCP:
        if conv not in self.channels:
            if len(self.channels) >= 8:
                raise BufferError("Too many camera conversations")
            def output(data):
                self.transport.sendto(data + authenticate(self.aes_key, data), self.peers.get(conv, self.peer))
            self.channels[conv] = KCP(conv, output, lambda data: self._message(conv, data))
        return self.channels[conv]

    def _count(self, group: str, name: str) -> None:
        counts = self.trace[group]
        if name in counts or len(counts) < MAX_TRACE:
            counts[name] = counts.get(name, 0) + 1

    def _message(self, conv: int, data: bytes) -> None:
        """Open a record with whichever session key fits, then route control or media."""
        for name, key in (("answer", self.aes_key), ("offer", self.offered_key)):
            try:
                plain = open_record(key, data)
            except ValueError:
                continue
            if conv == 0 and not plain.startswith(CONTROL_MAGIC):
                continue
            self._count("opened_with", name)
            if plain.startswith(CONTROL_MAGIC):
                self._control_reply(plain)
            else:
                if len(plain) >= 4:
                    self._count("media_commands", hex(struct.unpack_from("<I", plain)[0]))
                self._media(data, key)
            return
        self._count("opened_with", "none")

    def _control_reply(self, plain: bytes) -> None:
        """Keep only the shape and first bytes; a login reply could echo the token."""
        if len(self.trace["replies"]) >= MAX_TRACE or len(plain) < 8:
            return
        kind = struct.unpack_from("<I", plain, 4)[0]
        reply = {"type": hex(kind), "size": len(plain)}
        if kind == 1:
            reply["status"] = plain[8:12].hex()
        elif len(plain) >= 20:
            reply["sub"] = hex(struct.unpack_from("<I", plain, 12)[0])
            reply["data"] = plain[20:36].hex()
        self.trace["replies"].append(reply)

    async def _tick(self) -> None:
        while True:
            for channel in self.channels.values():
                channel.update(int(time.monotonic() * 1000) & 0xFFFFFFFF)
            if time.monotonic() - self.last_video > 30:
                raise TimeoutError("Camera media stalled")
            await asyncio.sleep(.01)

    def _set_audio_codec(self, codec: str) -> None:
        changed = self.audio_codec != codec
        self.audio_codec = codec
        self._audio_seen.set()
        if changed and self._on_audio_codec:
            self._on_audio_codec(codec)

    def _next_video_timestamp(self, timestamp_ms: int) -> int:
        """Advance one monotonic 90 kHz video timeline using capture ms when present."""
        now = time.monotonic()
        if timestamp_ms > 0:
            if self._video_last_ms is None:
                if self._video_last_monotonic is not None:
                    elapsed_ms = max(0, int((now - self._video_last_monotonic) * 1000))
                    step = elapsed_ms * 90 if elapsed_ms <= 60_000 else 3000
                    self.video_time = (self.video_time + step) & 0xFFFFFFFF
                self._video_last_ms = timestamp_ms
                self._video_last_monotonic = now
                return self.video_time
            delta_ms = timestamp_ms - self._video_last_ms
            self._video_last_ms = timestamp_ms
            self._video_last_monotonic = now
            if 0 <= delta_ms <= 60_000:
                return (self.video_time + delta_ms * 90) & 0xFFFFFFFF
            return (self.video_time + 3000) & 0xFFFFFFFF
        self._video_last_ms = None
        if self._video_last_monotonic is None:
            self._video_last_monotonic = now
            return int((now - self.epoch) * 90000) & 0xFFFFFFFF
        elapsed_ms = max(0, int((now - self._video_last_monotonic) * 1000))
        self._video_last_monotonic = now
        step = elapsed_ms * 90 if elapsed_ms <= 60_000 else 3000
        return (self.video_time + step) & 0xFFFFFFFF

    def _media(self, data: bytes, key: bytes | None = None) -> None:
        cmd, payload, rtp_pt, timestamp_ms = open_media_packet(key or self.aes_key, data)
        if cmd == 0x10003 and len(payload) >= 2:
            nal = payload[0] & 31
            self._count("nal_types", str(nal))
            if nal in (7, 8):
                self._seen_params.add(nal)
                if {7, 8}.issubset(self._seen_params):
                    self._video_params.set()
            end = bool(payload[1] & 0x40) if nal in (28, 29) else nal in (1, 5)
            if self.picture_ended:
                self.video_time = self._next_video_timestamp(timestamp_ms)
            self.picture_ended = end
            self.last_video = time.monotonic()
            self.stats["Video"] += 1
            self.packet("video", payload, self.video_time, end)
        elif cmd == 0x10005 and payload:
            if rtp_pt == 0:
                self.stats["Audio"] += 1
                self._set_audio_codec("PCMU/8000/1")
                self.audio_time = (self.audio_time + len(payload)) & 0xFFFFFFFF
                self.packet("audio", payload, self.audio_time, False)
            elif rtp_pt == 8:
                self.stats["Audio"] += 1
                self._set_audio_codec("PCMA/8000/1")
                self.audio_time = (self.audio_time + len(payload)) & 0xFFFFFFFF
                self.packet("audio", payload, self.audio_time, False)
            elif len(payload) % 2 == 0:
                self.stats["Audio"] += 1
                self._set_audio_codec("L16/8000/1")
                # L16 RTP is network byte order; the verified camera supplies little endian PCM.
                pcm = bytearray(payload)
                pcm[0::2], pcm[1::2] = payload[1::2], payload[0::2]
                self.audio_time = (self.audio_time + len(payload) // 2) & 0xFFFFFFFF
                self.packet("audio", bytes(pcm), self.audio_time, False)

    async def set_dp(self, index: str, value) -> None:
        await self.signaling.set_dp(index, value)

    async def close(self) -> None:
        try:
            if not self._owns_signaling and self._session_header and not self.signaling.failed.is_set():
                with suppress(OSError, ConnectionError, TimeoutError):
                    await asyncio.wait_for(
                        self.signaling.send(32, {"header": {**self._session_header, "type": "disconnect"}, "msg": {}}),
                        1,
                    )
        finally:
            tasks = list(self.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.transport:
                self.transport.close()
                self.transport = None
            if self._owns_signaling:
                await self.signaling.close()
            self.trace.setdefault("ended", "closed_here")
            self.trace["until"] = datetime.now(UTC).strftime("%H:%M:%S")
            self.failed.set()
