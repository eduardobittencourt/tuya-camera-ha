"""Protocol boundary tests: corruption, loss, reordering and resource bounds."""
import hashlib
import struct
import zlib

import pytest

from custom_components.tuya_camera.media.crypto import (
    decrypt,
    encrypt,
    encrypt_raw,
    open_media,
    open_media_packet,
    pack_signal,
    seal,
    unpack_signal,
    unpack_signal_bytes,
)
from custom_components.tuya_camera.media.kcp import HEADER, KCP
from custom_components.tuya_camera.media.lan import LanSession, LanSignaling
from custom_components.tuya_camera.media.rtsp import MediaSource

KEY = b"0123456789abcdef"


@pytest.mark.parametrize("length", range(24))
def test_short_signal_is_a_protocol_error(length):
    with pytest.raises(ValueError, match="Short LAN frame"):
        unpack_signal(KEY, bytes(length))


def test_authenticated_unknown_conversations_cannot_grow_peer_state():
    from custom_components.tuya_camera.media.crypto import authenticate

    session = LanSession({"local": {"host": "192.168.0.2", "local_key": KEY.decode()}}, "test", lambda *_: None)
    session.aes_key = KEY
    for conversation in range(100):
        body = HEADER.pack(conversation, 84, 0, 512, 0, 0, 0, 0)
        session.datagram_received(body + authenticate(KEY, body), (session.host, 1234))
    assert len(session.channels) == 8
    assert len(session.peers) == 8
    assert session.stats["Malformed"] == 92


def test_native_33_signal_layout_and_corruption():
    frame = pack_signal(KEY, 1, 32, {"header": {"type": "offer"}})
    assert struct.unpack_from("!IIII", frame)[:3] == (0x55AA, 1, 32)
    assert not frame[16:].startswith(b"3.3")
    assert unpack_signal(KEY, frame) == (32, {"header": {"type": "offer"}})
    control = pack_signal(KEY, 2, 7, {"dps": {"1": True}})
    assert control[16:31] == b"3.3" + bytes(12)
    # Device responses include a return code in front of the version prefix.
    body = bytes(4) + control[16:-8]
    response = struct.pack("!IIII", 0x55AA, 2, 7, len(body) + 8) + body
    response += struct.pack("!II", zlib.crc32(response), 0xAA55)
    assert unpack_signal(KEY, response)[1] == {"dps": {"1": True}}
    with pytest.raises(ValueError, match="checksum"):
        unpack_signal(KEY, frame[:-1] + b"\0")
    truncated = encrypt(KEY, b"hello")[:-1]
    with pytest.raises(ValueError):
        decrypt(KEY, truncated)


def test_native_34_signal_layout_and_corruption():
    import hmac

    frame = pack_signal(KEY, 1, 32, {"header": {"type": "offer"}}, version="3.4")
    assert struct.unpack_from("!IIII", frame)[:3] == (0x55AA, 1, 32)
    assert unpack_signal(KEY, frame, version="3.4") == (32, {"header": {"type": "offer"}})
    control = pack_signal(KEY, 2, 13, {"protocol": 5, "data": {"dps": {"101": True}}}, version="3.4")
    # Inner 3.4 header is encrypted inside the payload; unpack strips both retcode and 3.4 prefix.
    body = bytes(4) + control[16:-36]
    response = struct.pack("!IIII", 0x55AA, 2, 13, len(body) + 36) + body
    response += hmac.digest(KEY, response, hashlib.sha256) + struct.pack("!I", 0xAA55)
    assert unpack_signal(KEY, response, version="3.4") == (13, {"protocol": 5, "data": {"dps": {"101": True}}})
    raw_frame = pack_signal(KEY, 3, 3, b"0123456789abcdef", version="3.4")
    assert unpack_signal_bytes(KEY, raw_frame, version="3.4") == (3, b"0123456789abcdef")
    # A cmd=4 handshake nonce starting with b"3.4" must keep all 48 raw bytes intact.
    handshake_payload = b"3.4" + bytes(range(13)) + hmac.digest(KEY, b"0123456789abcdef", hashlib.sha256)
    handshake_frame = pack_signal(KEY, 4, 4, handshake_payload, version="3.4")
    assert unpack_signal_bytes(KEY, handshake_frame, version="3.4") == (4, handshake_payload)
    assert len(encrypt_raw(KEY, b"0123456789abcdef")) == 16
    with pytest.raises(ValueError, match="raw block"):
        encrypt_raw(KEY, b"short")
    with pytest.raises(ValueError, match="Short LAN frame"):
        unpack_signal(KEY, bytes(51), version="3.4")
    with pytest.raises(ValueError, match="checksum"):
        unpack_signal(KEY, frame[:-5] + bytes([frame[-5] ^ 1]) + frame[-4:], version="3.4")


@pytest.mark.parametrize(
    ("rtp_pt", "expected_codec", "expected_payload", "expected_step"),
    [
        (0, "PCMU/8000/1", b"\xff\x7f\xfe\x7e", 4),
        (8, "PCMA/8000/1", b"\xd5\x55\xd4\x54", 4),
        (None, "L16/8000/1", b"\x02\x01\x04\x03", 2),
    ],
)
def test_lan_media_detects_audio_codec_from_rtp_header(rtp_pt, expected_codec, expected_payload, expected_step):
    received = []
    session = LanSession({"local": {"host": "192.168.0.2", "local_key": KEY.decode()}}, "test", lambda *a: received.append(a))
    session.aes_key = KEY
    raw_audio = b"\x01\x02\x03\x04" if rtp_pt is None else expected_payload
    header = struct.pack("<I", 0x10005) + bytes(28)
    if rtp_pt is None:
        sub = struct.pack("<II", 0, 0)
    else:
        rtp_hdr = struct.pack("!BBHII", 0x80, rtp_pt, 1, 320, 11)
        sub = struct.pack("<I", len(rtp_hdr) + len(raw_audio)) + rtp_hdr
    sealed = seal(KEY, header + sub + raw_audio)
    assert open_media_packet(KEY, sealed) == (0x10005, raw_audio, rtp_pt, 0)
    session._media(sealed)
    assert session.audio_codec == expected_codec
    assert session._audio_seen.is_set()
    assert received == [("audio", expected_payload, expected_step, False)]


def test_open_media_packet_skips_rtp_csrc_extension_and_padding():
    payload = b"\xff\x7f\xfe\x7e"
    # V=2, P=1, X=1, CC=1 -> 0xB1; PT=0 (PCMU)
    rtp_hdr = struct.pack("!BBHII", 0xB1, 0, 1, 320, 11)
    csrc = struct.pack("!I", 0x11223344)
    ext = struct.pack("!HHI", 0xBEDE, 1, 0xAABBCCDD)
    padding = b"\x00\x02"
    rtp_pkt = rtp_hdr + csrc + ext + payload + padding
    header = struct.pack("<I", 0x10005) + bytes(28)
    sub = struct.pack("<I", len(rtp_pkt)) + rtp_pkt
    assert open_media_packet(KEY, seal(KEY, header + sub)) == (0x10005, payload, 0, 0)


def test_open_media_packet_preserves_legacy_long_audio_header_with_high_timestamp():
    payload = bytes(range(256)) + b"\xff"
    header = struct.pack("<I", 0x10005) + bytes(28)
    sub = struct.pack("<IQI", len(payload) + 12, 0x1_0000_00A0, 0)
    assert open_media_packet(KEY, seal(KEY, header + sub + payload)) == (0x10005, payload, None, 0)


def test_lan_media_uses_camera_capture_timestamp_ms_for_video_bursts():
    received = []
    session = LanSession({"local": {"host": "192.168.0.2", "local_key": KEY.decode()}}, "test", lambda *a: received.append(a))
    session.aes_key = KEY
    for frame_ms in (1_700_000_000_000, 1_700_000_000_125, 1_700_000_000_250):
        header = struct.pack("<IIQ16s", 0x10003, 0, frame_ms, bytes(16))
        sub = struct.pack("<II", 0, 0)
        session._media(seal(KEY, header + sub + b"\x41\x9a\x00"))
    assert [pkt[2] for pkt in received] == [0, 11250, 22500]


def test_lan_media_video_timestamp_stays_monotonic_across_missing_capture_timestamps(monkeypatch):
    import custom_components.tuya_camera.media.lan as media_lan

    now = [0.0]
    monkeypatch.setattr(media_lan.time, "monotonic", lambda: now[0])
    received = []
    session = LanSession({"local": {"host": "192.168.0.2", "local_key": KEY.decode()}}, "test", lambda *a: received.append(a))
    session.aes_key = KEY
    for t_mono, frame_ms in ((0.05, 1000), (0.06, 1250), (0.10, 0), (0.15, 1350), (0.25, 1450)):
        now[0] = t_mono
        header = struct.pack("<IIQ16s", 0x10003, 0, frame_ms, bytes(16))
        sub = struct.pack("<II", 0, 0)
        session._media(seal(KEY, header + sub + b"\x41\x9a\x00"))
    timestamps = [pkt[2] for pkt in received]
    assert timestamps == sorted(timestamps)
    assert timestamps[0] == 0
    assert timestamps[1] == 22500
    assert timestamps[2] > timestamps[1]
    assert timestamps[3] > timestamps[2]
    assert timestamps[4] == timestamps[3] + 9000


async def test_lan_session_close_cleans_up_transport_when_disconnect_cancelled():
    import asyncio
    from unittest.mock import Mock

    camera = {"camera_id": "cam34", "local": {"host": "192.168.0.50", "version": "3.4", "local_key": KEY.decode()}}
    signaling = LanSignaling(camera, "uid")
    started = asyncio.Event()

    async def blocked_send(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(10)

    signaling.send = blocked_send
    session = LanSession(camera, "uid", lambda *_: None, signaling=signaling)
    session._session_header = {"sessionid": "s1"}
    transport = Mock()
    session.transport = transport
    session.task(asyncio.sleep(10))

    close_task = asyncio.create_task(session.close())
    await asyncio.wait_for(started.wait(), 2)
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task

    transport.close.assert_called_once()
    assert session.transport is None
    assert not session.tasks
    assert session.failed.is_set()


async def test_lan_signaling_set_dp_preserves_unrelated_telemetry_and_events():
    from unittest.mock import AsyncMock

    camera = {
        "camera_id": "cam34",
        "local": {
            "host": "192.168.0.50",
            "version": "3.4",
            "local_key": KEY.decode(),
            "schema": [
                {"id": 101, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
                {"id": 142, "code": "sensor_temperature", "mode": "ro", "property": {"type": "value"}},
                {"id": 237, "code": "baby_cry_upload", "mode": "ro", "property": {"type": "string"}},
            ],
        },
    }
    signaling = LanSignaling(camera, "uid")
    signaling.send = AsyncMock()
    signaling.reports.put_nowait({"101": True, "142": 22})
    signaling.reports.put_nowait({"101": False, "237": "cry-fingerprint"})

    await signaling.set_dp("101", False)

    signaling.send.assert_awaited_once()
    assert signaling.reports.qsize() == 2
    assert signaling.reports.get_nowait() == {"142": 22}
    assert signaling.reports.get_nowait() == {"237": "cry-fingerprint"}


async def test_lan_signaling_unsolicited_report_does_not_consume_initial_status_marker():
    import asyncio

    camera = {
        "camera_id": "cam34",
        "local": {
            "host": "192.168.0.50",
            "version": "3.4",
            "local_key": KEY.decode(),
            "schema": [
                {"id": 101, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
                {"id": 237, "code": "baby_cry_upload", "mode": "ro", "property": {"type": "string"}},
            ],
        },
    }
    signaling = LanSignaling(camera, "uid")
    frames = iter([
        # Unsolicited push (cmd=8) arrives before the delayed initial DP_QUERY_NEW reply (cmd=16).
        pack_signal(KEY, 1, 8, {"dps": {"101": True}}, version="3.4"),
        pack_signal(KEY, 2, 16, {"dps": {"101": True, "237": "cached-cry-token"}}, version="3.4"),
        pack_signal(KEY, 3, 8, {"dps": {"237": "fresh-cry-token"}}, version="3.4"),
    ])

    async def next_frame():
        try:
            return next(frames)
        except StopIteration as err:
            raise asyncio.IncompleteReadError(b"", 16) from err

    signaling._read_raw_frame = next_frame
    with pytest.raises(asyncio.IncompleteReadError):
        await signaling._read_signals()

    first, first_initial = signaling.reports.get_nowait()
    second, second_initial = signaling.reports.get_nowait()
    third, third_initial = signaling.reports.get_nowait()
    assert first == {"101": True}
    assert first_initial is False
    assert "237" in second
    assert second_initial is True
    assert "237" in third
    assert third_initial is False
    assert second["237"] != third["237"]

    # Replay the startup ordering through the runtime before the first receive.
    from unittest.mock import AsyncMock, Mock

    from custom_components.tuya_camera.media.runtime import MediaRuntime

    for report in ((first, first_initial), (second, second_initial), (third, third_initial)):
        signaling.reports.put_nowait(report)
    runtime = Mock(media={}, legacy_wired={}, command_signalings={}, persistent_cameras={"cam34"}, signalings={"cam34": signaling})
    runtime.ensure_signaling = AsyncMock(return_value=signaling)
    assert await MediaRuntime.local_request(runtime, "cam34", "status") == {"dps": second}
    assert await MediaRuntime.local_request(runtime, "cam34", "receive") == {"dps": third}
    assert signaling.reports.empty()


async def test_lan_signaling_bounds_stalled_send_and_close(monkeypatch):
    import asyncio
    from unittest.mock import Mock

    import custom_components.tuya_camera.media.lan as media_lan

    monkeypatch.setattr(media_lan, "SIGNAL_WRITE_TIMEOUT", 0.05)
    monkeypatch.setattr(media_lan, "SIGNAL_CLOSE_TIMEOUT", 0.05)
    camera = {"camera_id": "cam34", "local": {"host": "192.168.0.50", "version": "3.4", "local_key": KEY.decode()}}
    signaling = LanSignaling(camera, "uid")
    writer = Mock()
    writer.transport = Mock()

    async def stall():
        await asyncio.sleep(10)

    writer.drain = stall
    writer.wait_closed = stall
    signaling.writer = writer

    with pytest.raises(TimeoutError):
        await signaling.send(9)
    assert signaling.failed.is_set()
    writer.transport.abort.assert_called_once()

    writer.transport.abort.reset_mock()
    await signaling.close()
    assert signaling.writer is None
    writer.close.assert_called_once()
    writer.transport.abort.assert_called_once()


def test_rtsp_audio_does_not_forward_mismatched_codec_after_describe():
    import asyncio
    from types import SimpleNamespace

    source = MediaSource(lambda _: None, lambda: None)
    source.session = SimpleNamespace(audio_codec="L16/8000/1")
    old_client = asyncio.Queue()
    source.consumers.add(old_client)
    assert "L16/8000/1" in source.sdp("rtsp://127.0.0.1:8554/cam", queue=old_client)

    source.session.audio_codec = "PCMU/8000/1"
    source.packet("audio", b"\xff\x7f", 160, False)
    assert old_client.empty()

    new_client = asyncio.Queue()
    source.consumers.add(new_client)
    assert "PCMU/8000/1" in source.sdp("rtsp://127.0.0.1:8554/cam", queue=new_client)
    source.packet("audio", b"\xff\x7f", 320, False)
    assert old_client.empty()
    assert new_client.qsize() == 1


def test_rtsp_sdp_includes_sprop_parameter_sets_when_sps_pps_present():
    import base64

    source = MediaSource(lambda _: None, lambda: None)
    sps = b"\x27\x4d\x00\x33"
    pps = b"\x28\xee\x3c\x80"
    source.packet("video", sps, 0, False)
    source.packet("video", pps, 0, False)
    sdp = source.sdp("rtsp://127.0.0.1:8554/cam")
    expected = f"sprop-parameter-sets={base64.b64encode(sps).decode()},{base64.b64encode(pps).decode()}"
    assert expected in sdp


@pytest.mark.parametrize("long", [False, True])
@pytest.mark.parametrize("legacy_ts", [100, 160])
def test_media_header_forms_and_padding(long, legacy_ts):
    nal = b"\x65" + bytes(range(256))
    header = struct.pack("<I", 0x10003) + bytes(28)
    sub = struct.pack("<IQI", len(nal) + 12, legacy_ts, 0) if long else struct.pack("<II", legacy_ts, 0)
    sealed = seal(KEY, header + sub + nal)
    assert open_media(KEY, sealed) == (0x10003, nal)
    with pytest.raises(ValueError):
        open_media(KEY, sealed[:-1])


def test_kcp_wire_vector_and_retransmission():
    wire, messages = [], []
    sender = KCP(23, wire.append, messages.append)
    sender.send(b"hello")
    sender.update(100)
    assert wire[0] == HEADER.pack(23, 81, 0, 512, 100, 0, 0, 5) + b"hello"
    wire.clear()
    sender.update(500)  # Lost first datagram: retransmit it.
    assert len(wire) == 1
    ack = HEADER.pack(23, 82, 0, 512, 500, 0, 1, 0)
    sender.input(ack, 510)
    sender.update(1500)
    assert not sender.sending
    assert not messages


def test_kcp_loss_duplicates_reordering_and_wrap():
    left_wire, right_wire, received = [], [], []
    left = KCP(1, left_wire.append, lambda _: None)
    right = KCP(1, right_wire.append, received.append)
    payload = bytes(range(256)) * 100
    left.send(payload)
    left.update(0xFFFFFFF0)
    packets = list(left_wire)
    left_wire.clear()
    # Lose first packet, reverse all others, deliver duplicates.
    for packet in reversed(packets[1:]):
        right.input(packet, 0xFFFFFFF5)
        right.input(packet, 0xFFFFFFF5)
    assert not received
    for packet in right_wire:
        left.input(packet, 10)
    left.update(400)
    for packet in left_wire:
        right.input(packet, 401)
    assert received == [payload]
    assert not right.pending
    assert not right.fragments
    assert hashlib.sha256(received[0]).digest() == hashlib.sha256(payload).digest()


def test_kcp_rejects_bad_lengths_and_limits_memory():
    channel = KCP(1, lambda _: None, lambda _: None)
    with pytest.raises(ValueError):
        channel.input(HEADER.pack(1, 81, 0, 512, 0, 0, 0, 100), 0)
    assert not channel.pending
    oversized = bytes(1376 * 256)
    with pytest.raises(BufferError):
        channel.send(oversized)
    # Far-future data cannot allocate outside the receive window.
    channel.input(HEADER.pack(1, 81, 0, 512, 0, 999999, 0, 1) + b"x", 0)
    assert not channel.pending


async def test_cancelled_source_start_releases_session_and_consumer():
    import asyncio
    from unittest.mock import AsyncMock
    session = AsyncMock()
    async def factory(packet):
        await asyncio.sleep(60)
        return session
    source = MediaSource(factory, lambda: None)
    task = asyncio.create_task(source.acquire())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not source.consumers
    assert source.session is None


def test_camera_address_follows_only_exact_private_mac(monkeypatch):
    from custom_components.tuya_camera.media.lan import resolve_host
    monkeypatch.setattr("pathlib.Path.read_text", lambda _: "192.168.0.22 0 0 aa:bb:cc:dd:ee:ff 0 eth0\n203.0.113.5 0 0 aa:bb:cc:dd:ee:01 0 eth0")
    assert resolve_host({"mac": "AA-BB-CC-DD-EE-FF", "host": "192.168.0.10"}) == "192.168.0.22"
    assert resolve_host({"mac": "00:11:22:33:44:55", "host": "192.168.0.10"}) == "192.168.0.10"


def test_main_level_normalization_in_sdp_and_rtp():
    import asyncio
    import base64

    source = MediaSource(lambda _: None, lambda: None)
    queue = asyncio.Queue()
    source.consumers.add(queue)
    sps = bytes.fromhex("274d0033e7402802dd35010101f0000003001000000301034000208800030cc37fff0280")
    expected = sps[:3] + b"\x1f" + sps[4:]
    source.packet("video", sps, 0, False)
    source.packet("video", b"\x28\xee\x3c\x80", 0, False)
    source.packet("video", b"\x65\x01", 0, True)
    assert base64.b64encode(expected).decode() in source.sdp("rtsp://localhost")
    assert queue.get_nowait()[1][12:] == expected
    queue.get_nowait()
    assert queue.get_nowait()[1][12:] == expected


def test_main_level_preserves_unsupported_sps():
    from custom_components.tuya_camera.media.h264 import normalize_sps

    sps = bytes.fromhex("274d0033e7402802dd35010101f0000003001000000301034000208800030cc37fff0280")
    for length in range(len(sps)):
        assert normalize_sps(sps[:length]) == sps[:length]
    for index, value in ((1, 100), (3, 31), (6, 40 + 1), (8, sps[8] ^ 0x04), (22, 8), (24, 0x7F)):
        changed = sps[:index] + bytes([value]) + sps[index + 1:]
        assert normalize_sps(changed) == changed


@pytest.mark.parametrize("version,battery,cmd,ready", [
    ("3.3", True, 10, True),
    ("3.3", True, 8, False),
    ("3.3", False, 10, False),
    ("3.4", True, 16, False),
])
async def test_empty_query_reply_only_unblocks_legacy_battery_offer(version, battery, cmd, ready):
    import asyncio
    from unittest.mock import AsyncMock

    schema = [{"id": 145, "code": "wireless_electricity", "property": {"type": "value"}}] if battery else []
    signaling = LanSignaling({"local": {"host": "127.0.0.1", "version": version,
                                       "local_key": KEY.decode(), "schema": schema}}, "uid")
    signaling._read_raw_frame = AsyncMock(side_effect=[
        pack_signal(KEY, 1, cmd, {}, version=version), asyncio.IncompleteReadError(b"", 16),
    ])
    with pytest.raises(asyncio.IncompleteReadError):
        await signaling._read_signals()
    assert signaling.initial_report.is_set() is ready
    assert not signaling.usable_report.is_set()
    assert not signaling.battery_received.is_set()
    assert not signaling.values
    assert signaling.reports.empty()


async def test_cancelled_stream_close_waiter_does_not_cancel_runtime_stop():
    import asyncio
    from unittest.mock import Mock

    signaling = LanSignaling({"local": {"host": "127.0.0.1", "local_key": KEY.decode()}}, "uid")
    writer = signaling.writer = Mock()
    # StreamWriter.wait_closed reuses the protocol's future on every call.
    waiter = asyncio.get_running_loop().create_future()
    closing = asyncio.Event()

    async def wait_closed():
        closing.set()
        await waiter

    writer.wait_closed = wait_closed
    release = asyncio.create_task(signaling.close())
    await asyncio.wait_for(closing.wait(), 1)
    release.cancel()
    with pytest.raises(asyncio.CancelledError):
        await release
    assert waiter.cancelled()
    await signaling.close()
    assert signaling.writer is None
    writer.transport.abort.assert_called_once()
    assert signaling.signals.get_nowait() is None
