"""Integration-owned media lifecycle and private RTSP boundary."""
import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.tuya_camera.config_flow import entry_data
from custom_components.tuya_camera.media.cloud import MediaAuthenticationError, MediaError
from custom_components.tuya_camera.media.lan import LanSession
from custom_components.tuya_camera.media.rtsp import MediaSource, RtspConnection, RtspServer
from custom_components.tuya_camera.media.runtime import MediaRuntime

from .test_config_flow import LOGIN
from .test_python_transport import KEY


@pytest.mark.parametrize("lan", [False, True])
async def test_runtime_opens_selected_transport_and_reuses_cloud_configuration(lan):
    runtime = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    camera = {"camera_id": "camera", "local": {"host": "192.168.0.2"}}
    runtime.sources["camera"] = {}
    runtime.configs["camera"] = {"cached": True}
    session = AsyncMock()
    session.hevc = True
    packet = Mock()
    with patch("custom_components.tuya_camera.media.runtime.LanSession", return_value=session) as local, \
         patch("custom_components.tuya_camera.media.runtime.CloudSession", return_value=session) as cloud:
        assert await runtime._open(camera, lan, packet) is session
    session.start.assert_awaited_once()
    session.close.assert_not_awaited()
    if lan:
        session.connect.assert_awaited_once()
        runtime.on_audio_codec = Mock()
        callback = local.call_args.kwargs["on_audio_codec"]
        local.assert_called_once_with(camera, runtime.data["uid"], packet, signaling=None, on_audio_codec=callback)
        callback("PCMA/8000/1")
        runtime.on_audio_codec.assert_called_once_with("camera", "PCMA/8000/1")
        assert runtime.sources["camera"]["audio_codec"] == "PCMA/8000/1"
        with patch("custom_components.tuya_camera.media.runtime.LanSession") as retry:
            runtime._lan_session(camera, packet)
            assert retry.call_args.args[0]["local"]["audio_codec"] == "PCMA/8000/1"
        cloud.assert_not_called()
    else:
        cloud.assert_called_once_with(runtime.account, camera, packet, {"cached": True})
        assert runtime.sources["camera"]["hevc"]


@pytest.mark.parametrize("error", [RuntimeError("private-response"), MediaAuthenticationError("expired"),
                                 asyncio.CancelledError()])
async def test_runtime_start_failure_closes_session_and_preserves_cancellation(error):
    runtime = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    session = AsyncMock()
    session.start.side_effect = error
    expected = MediaError if type(error) is RuntimeError else type(error)
    packet = Mock()
    with patch("custom_components.tuya_camera.media.runtime.CloudSession", return_value=session), \
         pytest.raises(expected) as raised:
        await runtime._open({"camera_id": "camera"}, False, packet)
    session.close.assert_awaited_once()
    assert "private-response" not in str(raised.value)
    assert runtime.camera_status["camera"]["state"] == "error"


async def test_failed_cloud_wake_closes_broker_and_lan_session():
    runtime = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    broker = AsyncMock()
    broker.wake.side_effect = RuntimeError("private-response")
    runtime.account.broker = AsyncMock(return_value=broker)
    session = AsyncMock()
    session.connect.side_effect = OSError()
    camera = {"camera_id": "camera", "local": {"host": "192.168.0.2"}}
    packet = Mock()
    with patch("custom_components.tuya_camera.media.runtime.LanSession", return_value=session), \
         pytest.raises(MediaError, match="media connection failed"):
        await runtime._open(camera, True, packet)
    broker.wake.assert_awaited_once()
    broker.close.assert_awaited_once()
    session.start.assert_not_awaited()
    assert session.close.await_count >= 1
    assert runtime.camera_status["camera"]["cloud_wakes"] == 1
    assert runtime.camera_status["camera"]["activity"] == {"media_starts": 1}


async def test_local_media_operations_share_active_session_and_return_copies():
    runtime = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    session = LanSession({"local": {"host": "192.168.0.2", "local_key": KEY.decode()}}, "test", Mock())
    session.values = {"1": True}
    session.set_dp = AsyncMock()
    runtime.media["camera"] = Mock(session=session)
    status = await runtime.local_request("camera", "status")
    status["dps"].clear()
    assert session.values == {"1": True}
    stats = await runtime.local_request("camera", "stats")
    stats["dps"].clear()
    assert session.stats
    session.reports.put_nowait({"1": False})
    assert await runtime.local_request("camera", "receive") == {"dps": {"1": False}}
    assert await runtime.local_request("camera", "receive") == {"dps": {}}
    assert await runtime.local_request("camera", "set", index="1", value=False) == {"dps": {}}
    session.set_dp.assert_awaited_once_with("1", False)
    with pytest.raises(MediaError, match="Unsupported"):
        await runtime.local_request("camera", "unknown")
    session.failed.set()
    with pytest.raises(MediaError, match="inactive"):
        await runtime.local_request("camera", "status")
    with pytest.raises(MediaError, match="inactive"):
        await runtime.local_request("missing", "status")


@pytest.mark.parametrize("partial", [
    b"D",
    b"GET_PARAMETER rtsp://127.0.0.1/camera RTSP/1.0\r\nContent-Length: 4\r\n\r\nx",
    b"$\x00\x00\x04x",
])
async def test_partial_rtsp_request_times_out_and_releases_client(socket_enabled, monkeypatch, partial):
    monkeypatch.setattr("custom_components.tuya_camera.media.rtsp.REQUEST_TIMEOUT", .05)
    server = RtspServer({})
    await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(partial)
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 1) == b""
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()
    assert not server.tasks


async def test_cancel_after_acquisition_retains_lease_for_cleanup():
    session = AsyncMock()
    session.failed = asyncio.Event()
    source = MediaSource(AsyncMock(return_value=session), lambda: None)
    connection = RtspConnection({"/camera": source}, AsyncMock(), AsyncMock())
    connection.reader.at_eof = lambda: False
    original = source.acquire

    async def acquire_and_cancel(**kwargs):
        queue = await original(**kwargs)
        asyncio.get_running_loop().call_soon(describing.cancel)
        return queue

    source.acquire = acquire_and_cancel
    describing = asyncio.create_task(connection.describe("1", "rtsp://127.0.0.1/camera", "/camera"))
    try:
        with pytest.raises(asyncio.CancelledError):
            await describing
        assert connection.queue in source.consumers
        await source.release(connection.queue)
        session.close.assert_awaited_once()
        assert not source.consumers
    finally:
        await source.stop()


async def test_runtime_uses_no_binary_and_unload_closes_listener(socket_enabled):
    runtime = MediaRuntime(AsyncMock(), entry_data(LOGIN), lambda: None, lambda: None)
    runtime.account.call = AsyncMock(return_value={})
    await runtime.start()
    assert runtime.ready
    assert all(source["path"].startswith("/") for source in runtime.sources.values())
    assert all(runtime.source_url(cid).startswith("rtsp://127.0.0.1:") for cid in runtime.sources)
    port = runtime.server.port
    await runtime.stop()
    assert not runtime.ready
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


def direct_runtime():
    data = entry_data(LOGIN)
    data["cameras"] = [
        {"camera_id": cid, "local": {"host": "127.0.0.1", "version": "3.4", "media_password": "synthetic",
                                     "schema": [{"code": "basic_indicator"}]}}
        for cid in ("a", "b")
    ]
    return MediaRuntime(AsyncMock(), data, Mock(), Mock())


async def test_optional_direct_bind_is_lazy_and_retries_after_failure(socket_enabled):
    runtime = direct_runtime()
    await runtime.start()
    try:
        assert not runtime.direct_servers
        with patch.object(RtspServer, "start", side_effect=OSError):
            assert await runtime.direct_url("a") is None
        assert runtime.ready
        assert runtime.server.server.is_serving()
        assert not runtime.direct_servers
        assert await runtime.direct_url("b")
        first, second = await asyncio.gather(runtime.direct_url("a"), runtime.direct_url("a"))
        assert first == second
        assert first != runtime.source_url("a")
        assert first.startswith("rtsp://127.0.0.1:")
    finally:
        await runtime.stop()
    assert await runtime.direct_url("a") is None


async def test_cancelled_direct_lookup_closes_bound_socket(socket_enabled):
    runtime = direct_runtime()
    await runtime.start()
    bound = asyncio.Event()
    ports = []
    start_serving = asyncio.Server.start_serving

    async def delayed_start(server):
        await start_serving(server)
        ports.append(server.sockets[0].getsockname()[1])
        bound.set()
        await asyncio.Event().wait()

    try:
        with patch.object(asyncio.Server, "start_serving", delayed_start):
            lookup = asyncio.create_task(runtime.direct_url("a"))
            await asyncio.wait_for(bound.wait(), 2)
            lookup.cancel()
            with pytest.raises(asyncio.CancelledError):
                await lookup
        assert not runtime.direct_servers
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", ports[0])
        assert await runtime.direct_url("a")
    finally:
        await runtime.stop()


async def test_unload_during_direct_bind_closes_listener(socket_enabled):
    runtime = direct_runtime()
    await runtime.start()
    started = asyncio.Event()
    resume = asyncio.Event()
    bind = RtspServer.start
    listeners = []

    async def delayed_start(server):
        await bind(server)
        listeners.append(server)
        started.set()
        await resume.wait()

    with patch.object(RtspServer, "start", delayed_start):
        lookup = asyncio.create_task(runtime.direct_url("a"))
        await asyncio.wait_for(started.wait(), 2)
        asyncio.get_running_loop().call_soon(resume.set)
        await asyncio.wait_for(runtime.stop(), 2)
        assert await lookup is None
    assert not runtime.direct_servers
    assert listeners[0].server is None


async def test_direct_playback_slots_require_valid_describe(socket_enabled):
    runtime = direct_runtime()
    await runtime.start()
    url = await runtime.direct_url("a")
    other = await runtime.direct_url("b")
    first, second = (runtime.direct_servers[cid] for cid in ("a", "b"))
    session = AsyncMock(hevc=False, audio_codec="PCMU/8000/1", failed=asyncio.Event())
    runtime.media["a"].factory = AsyncMock(return_value=session)
    writers = []

    async def connect(server):
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writers.append(writer)
        return reader, writer

    async def options(server):
        reader, writer = await connect(server)
        writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
        await writer.drain()
        assert b"200 OK" in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1)

    async def describe(path, status):
        reader, writer = await connect(first)
        writer.write(f"DESCRIBE {path} RTSP/1.0\r\nCSeq: 2\r\n\r\n".encode())
        await writer.drain()
        assert status in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)

    try:
        assert first.limit == 4
        for _ in range(first.limit):
            await options(first)
        await describe(other, b"404")
        assert not first.clients
        runtime.media["a"].factory.assert_not_awaited()
        for _ in range(first.limit):
            await describe(url, b"200 OK")
        assert len(first.clients) == 4
        assert len(first.pending) == 4
        await describe(url, b"503")
        assert await runtime.direct_url("a") is None
        assert await runtime.direct_url("b") == other
        await options(second)
        await options(runtime.server)
        assert len(second.pending) == 1
        assert len(runtime.server.clients) == 1
    finally:
        await asyncio.wait_for(runtime.stop(), 2)
        for writer in writers:
            writer.close()
            await writer.wait_closed()
    assert not runtime.direct_servers
    assert not first.tasks
    assert not second.tasks
    assert not first.pending
    session.close.assert_awaited_once()


async def rtsp_request(reader, writer, method, url, header=""):
    writer.write(f"{method} {url} RTSP/1.0\r\nCSeq: 1\r\n{header}\r\n".encode())
    await writer.drain()
    response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
    assert response.startswith(b"RTSP/1.0 200 ")
    if method == "DESCRIBE":
        length = int(response.split(b"Content-Length: ")[1].split(b"\r")[0])
        await asyncio.wait_for(reader.readexactly(length), 2)


async def start_rtsp_playback(reader, writer, url):
    await rtsp_request(reader, writer, "SETUP", url + "/video",
                       "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
    await rtsp_request(reader, writer, "PLAY", url)


async def test_direct_disconnect_during_startup_preserves_ha_availability(hass, socket_enabled):
    from custom_components.tuya_camera.camera import TuyaCamera

    runtime = direct_runtime()
    await runtime.start()
    runtime.sources["a"]["audio_codec"] = "PCMU/8000/1"
    relay = Mock(active_processes=0, snapshot=AsyncMock(return_value=b"jpeg"), url="http://127.0.0.1/relay")
    entry = Mock()
    entry.runtime_data.media = runtime
    entry.runtime_data.relays = {"a": relay}
    camera = TuyaCamera(entry, {"camera_id": "a", "camera_name": "Synthetic"})
    camera.hass = hass
    camera.entity_id = "camera.synthetic"
    started = asyncio.Event()

    async def start():
        started.set()
        await asyncio.Future()

    session = AsyncMock()
    session.start.side_effect = start
    signaling = AsyncMock()
    runtime.ensure_signaling = AsyncMock(return_value=signaling)
    runtime._lan_session = Mock(return_value=session)
    try:
        url = await camera.stream_source()
        direct = runtime.direct_servers["a"]
        _, writer = await asyncio.open_connection("127.0.0.1", direct.port)
        writer.write(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
        await asyncio.wait_for(started.wait(), 2)
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(asyncio.gather(*direct.tasks), 2)
        session.close.assert_awaited_once()
        signaling.close.assert_not_awaited()
        assert not runtime.media["a"].consumers
        assert camera.available
        assert camera.extra_state_attributes["connection_status"] == "standby"
        assert await camera.async_camera_image() == b"jpeg"
        with patch("custom_components.tuya_camera.camera.get_dynamic_camera_stream_settings", AsyncMock()), \
             patch("custom_components.tuya_camera.camera.create_stream") as create:
            assert await camera.async_create_stream() is create.return_value
    finally:
        await runtime.stop()


async def test_cancelled_lan_recovery_preserves_existing_error():
    runtime = direct_runtime()
    camera = runtime.data["cameras"][0]
    runtime.persistent_cameras["a"] = camera
    runtime.state("a", "error")
    runtime.ensure_signaling = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await runtime._open(camera, True, Mock())
    assert runtime.camera_status["a"]["state"] == "error"
    assert not runtime._starting_media


async def test_cached_direct_url_waits_for_a_released_slot(socket_enabled, monkeypatch):
    from custom_components.tuya_camera.media import rtsp

    monkeypatch.setattr(rtsp, "MAX_DIRECT_CLIENTS", 1)
    runtime = direct_runtime()
    await runtime.start()
    source = runtime.media["a"]
    source.factory = AsyncMock(side_effect=lambda _: AsyncMock(
        hevc=False, audio_codec="PCMU/8000/1", failed=asyncio.Event(),
    ))
    writers = []
    try:
        url = await runtime.direct_url("a")
        server = runtime.direct_servers["a"]
        reader, first = await asyncio.open_connection("127.0.0.1", server.port)
        writers.append(first)
        await rtsp_request(reader, first, "DESCRIBE", url)
        assert await runtime.direct_url("a") is None
        cached, second = await asyncio.open_connection("127.0.0.1", server.port)
        writers.append(second)
        waiting = asyncio.Event()
        acquire = server._direct_slots.acquire

        async def wait_for_slot():
            waiting.set()
            return await acquire()

        with patch.object(server._direct_slots, "acquire", wait_for_slot):
            request = asyncio.create_task(rtsp_request(cached, second, "DESCRIBE", url))
            try:
                await asyncio.wait_for(waiting.wait(), 2)
                assert not request.done()
                assert len(source.consumers) == 1
            finally:
                first.close()
                await asyncio.wait_for(request, 2)
        assert len(server.clients) == 1
        assert len(source.consumers) == 1
    finally:
        for writer in writers:
            writer.close()
        await runtime.stop()


async def test_direct_play_deadline_only_expires_idle_viewer(socket_enabled, monkeypatch):
    from custom_components.tuya_camera.media import rtsp

    monkeypatch.setattr(rtsp, "DIRECT_PLAY_TIMEOUT", .3)
    runtime = direct_runtime()
    await runtime.start()
    session = AsyncMock(hevc=False, audio_codec="PCMU/8000/1", failed=asyncio.Event())
    source = runtime.media["a"]
    source.factory = AsyncMock(return_value=session)
    writers = []
    try:
        url = await runtime.direct_url("a")
        server = runtime.direct_servers["a"]
        active, viewer = await asyncio.open_connection("127.0.0.1", server.port)
        writers.append(viewer)
        await rtsp_request(active, viewer, "DESCRIBE", url)
        await start_rtsp_playback(active, viewer, url)
        idle, stalled = await asyncio.open_connection("127.0.0.1", server.port)
        writers.append(stalled)
        await rtsp_request(idle, stalled, "DESCRIBE", url)
        await rtsp_request(idle, stalled, "GET_PARAMETER", url)
        assert await asyncio.wait_for(idle.read(), 2) == b""
        await rtsp_request(active, viewer, "GET_PARAMETER", url)
        assert len(source.consumers) == 1
        session.close.assert_not_awaited()
    finally:
        for writer in writers:
            writer.close()
        await runtime.stop()
    session.close.assert_awaited_once()


@pytest.mark.parametrize("playing", [False, True])
async def test_failed_direct_session_releases_camera_for_internal_reader(socket_enabled, playing):
    runtime = direct_runtime()
    await runtime.start()
    first, replacement = [
        AsyncMock(hevc=False, audio_codec="PCMU/8000/1", failed=asyncio.Event()) for _ in range(2)
    ]
    source = runtime.media["a"]
    source.factory = AsyncMock(side_effect=[first, replacement])
    writers = []
    try:
        url = await runtime.direct_url("a")
        direct = runtime.direct_servers["a"]
        reader, writer = await asyncio.open_connection("127.0.0.1", direct.port)
        writers.append(writer)
        await rtsp_request(reader, writer, "DESCRIBE", url)
        if playing:
            await start_rtsp_playback(reader, writer, url)
        await rtsp_request(reader, writer, "GET_PARAMETER", url)
        first.failed.set()
        # No TEARDOWN, client disconnect or additional request to trigger cleanup.
        await asyncio.wait_for(asyncio.shield(source.monitor), 1)
        assert await asyncio.wait_for(reader.read(), 1) == b""
        await asyncio.wait_for(asyncio.gather(*direct.tasks), 1)
        assert not source.consumers
        assert not direct.clients
        first.close.assert_awaited_once()
        internal, relay = await asyncio.open_connection("127.0.0.1", runtime.server.port)
        writers.append(relay)
        await rtsp_request(internal, relay, "DESCRIBE", runtime.source_url("a"))
        assert source.session is replacement
    finally:
        for writer in writers:
            writer.close()
        await runtime.stop()
    replacement.close.assert_awaited_once()


async def test_direct_handshake_is_bounded_across_options(socket_enabled, monkeypatch):
    from custom_components.tuya_camera.media import rtsp

    monkeypatch.setattr(rtsp, "MAX_PENDING_DIRECT", 1)
    monkeypatch.setattr(rtsp, "DIRECT_HANDSHAKE_TIMEOUT", .25)
    runtime = direct_runtime()
    await runtime.start()
    url = await runtime.direct_url("a")
    server = runtime.direct_servers["a"]
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    try:
        async with asyncio.timeout(2):
            writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
            assert b"200 OK" in await reader.readuntil(b"\r\n\r\n")
            assert await runtime.direct_url("a") is None
            rejected, extra = await asyncio.open_connection("127.0.0.1", server.port)
            try:
                assert await rejected.read() == b""
            finally:
                extra.close()
                await extra.wait_closed()
            while not reader.at_eof():
                writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 2\r\n\r\n")
                if not await reader.read(1024):
                    break
                await asyncio.sleep(.03)
            assert await runtime.direct_url("a") == url
    finally:
        writer.close()
        await writer.wait_closed()
        await runtime.stop()


@pytest.mark.parametrize(("initial", "negotiated", "silence"), [
    ("L16/8000/1", "PCMU/8000/1", b"\xfe"),
    ("PCMA/8000/1", "PCMA/8000/1", b"\xd5"),
    ("PCMU/8000/1", "PCMU/8000/1", b"\xfe"),
])
async def test_cached_direct_url_keeps_g711_when_camera_switches_to_l16(initial, negotiated, silence):
    session = AsyncMock()
    session.audio_codec = initial
    session.failed = asyncio.Event()
    source = MediaSource(AsyncMock(return_value=session), Mock())
    direct = await source.acquire(direct=True)
    try:
        source.packet("audio", bytes(8), 4, False)
        assert direct.empty()
        assert negotiated in source.sdp("rtsp://127.0.0.1/direct", queue=direct)
        session.audio_codec = "L16/8000/1"
        internal = await source.acquire()
        assert "L16/8000/1" in source.sdp("rtsp://127.0.0.1/internal", queue=internal)
        # Signed big-endian samples +4096 and -4096 distinguish the two laws and byte orders.
        pcm = b"\x10\x00\xf0\x00" * 80
        source.packet("audio", pcm, 164, False)
        _, native = direct.get_nowait()
        _, raw = internal.get_nowait()
        assert native[:12] == raw[:12]
        expected = b"\xaf\x2f" if negotiated.startswith("PCMU") else b"\x85\x1a"
        assert native[12:] == expected * 80
        assert raw[12:] == pcm
        session.audio_codec = "PCMA/8000/1" if negotiated.startswith("PCMU") else "PCMU/8000/1"
        source.packet("audio", b"\xd5" * 160 if negotiated.startswith("PCMU") else b"\xff" * 160, 324, False)
        assert direct.get_nowait()[1][12:] == silence * 160
        assert internal.empty()
        await source.release(direct)
        assert not source._direct
        assert source.session is session
        await source.release(internal)
    finally:
        await source.stop()
    session.close.assert_awaited_once()


async def test_rtsp_shares_session_and_stops_after_last_reader(socket_enabled):
    session = AsyncMock()
    session.hevc, session.audio_codec = False, "L16/8000/1"
    session.failed = asyncio.Event()
    factory = AsyncMock(return_value=session)
    source = MediaSource(factory, lambda: None)
    server = RtspServer({"/camera": source})
    await server.start()
    writers = []
    try:
        for _ in range(2):
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            writers.append(writer)
            writer.write(f"DESCRIBE rtsp://127.0.0.1:{server.port}/camera RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
            await writer.drain()
            response = await reader.readuntil(b"\r\n\r\n")
            assert b"200 OK" in response
        assert factory.await_count == 1
        assert len(source.consumers) == 2
        writers[0].close()
        await writers[0].wait_closed()
        await asyncio.sleep(.05)
        assert len(source.consumers) == 1
        session.close.assert_not_awaited()
    finally:
        for writer in writers:
            writer.close()
        await server.stop()
    session.close.assert_awaited_once()
    assert not server.tasks
    assert source.session is None


async def test_disconnect_cancels_pending_camera_negotiation(socket_enabled):
    started, closed = asyncio.Event(), asyncio.Event()
    async def factory(packet):
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            closed.set()
    source = MediaSource(factory, lambda: None)
    server = RtspServer({"/camera": source})
    await server.start()
    try:
        _, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(f"DESCRIBE rtsp://127.0.0.1:{server.port}/camera RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
        await writer.drain()
        await asyncio.wait_for(started.wait(), 1)
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(closed.wait(), 1)
        assert not source.consumers
        assert source.session is None
    finally:
        await server.stop()


async def test_shutdown_during_disconnected_reader_cleanup(socket_enabled):
    closing = asyncio.Event()
    calls = 0
    async def close():
        nonlocal calls
        calls += 1
        if calls == 1:
            closing.set()
            await asyncio.sleep(60)
    session = AsyncMock()
    session.close.side_effect = close
    session.failed = asyncio.Event()
    session.hevc, session.audio_codec = False, "L16/8000/1"
    source = MediaSource(AsyncMock(return_value=session), lambda: None)
    server = RtspServer({"/camera": source})
    await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    writer.write(f"DESCRIBE rtsp://127.0.0.1:{server.port}/camera RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
    await writer.drain()
    assert b"200 OK" in await reader.readuntil(b"\r\n\r\n")
    writer.close()
    await writer.wait_closed()
    await asyncio.wait_for(closing.wait(), 1)
    await asyncio.wait_for(server.stop(), 1)
    assert not server.tasks
    assert not source.consumers
    assert source.session is None


async def test_failed_session_rejects_overlapping_reader_then_reconnects():
    failed, replacement = AsyncMock(), AsyncMock()
    for session in (failed, replacement):
        session.failed = asyncio.Event()
        session.hevc, session.audio_codec = False, "L16/8000/1"
    factory = AsyncMock(side_effect=[failed, replacement])
    source = MediaSource(factory, lambda: None)
    old = await source.acquire()
    failed.failed.set()
    # Test before the monitor gets a chance to notify existing readers.
    with pytest.raises(ConnectionError, match="recovering"):
        await source.acquire()
    assert source.consumers == {old}
    assert await asyncio.wait_for(old.get(), 1) is None
    await source.release(old)
    failed.close.assert_awaited_once()
    new = await source.acquire()
    try:
        assert source.session is replacement
        assert source.consumers == {new}
        assert factory.await_count == 2
        replacement.close.assert_not_awaited()
    finally:
        await source.release(new)
    replacement.close.assert_awaited_once()


@pytest.mark.parametrize("failed", [False, True])
async def test_interrupted_last_release_cleans_old_session_before_reconnecting(failed):
    """An interrupted close without readers must not poison all later requests."""
    closing, closed = asyncio.Event(), asyncio.Event()
    first, replacement = AsyncMock(), AsyncMock()
    for session in (first, replacement):
        session.failed = asyncio.Event()
        session.hevc, session.audio_codec = False, "L16/8000/1"

    async def close():
        if first.close.await_count == 1:
            closing.set()
            await asyncio.Future()
        closed.set()

    first.close.side_effect = close

    async def factory(_packet):
        if open_session.await_count == 1:
            return first
        assert closed.is_set()
        return replacement

    open_session = AsyncMock(side_effect=factory)
    ended = Mock()
    source = MediaSource(open_session, lambda: None, ended)
    old = await source.acquire()
    source.parameters[7] = b"old codec parameters"
    source.video_seen, source.last_report = True, 1
    if failed:
        first.failed.set()
    release = asyncio.create_task(source.release(old))
    await asyncio.wait_for(closing.wait(), 1)
    release.cancel()
    with pytest.raises(asyncio.CancelledError):
        await release
    assert not source.consumers
    assert source.session is first
    try:
        new = await source.acquire()
        assert source.session is replacement
        assert source.consumers == {new}
        assert open_session.await_count == 2
        assert first.close.await_count == 2
        assert not source.parameters
        assert not source.video_seen
        assert source.last_report == 0
        ended.assert_called_once_with(failed)
    finally:
        await source.stop()
    replacement.close.assert_awaited_once()


async def test_rtsp_request_recovers_after_interrupted_reader_cleanup(socket_enabled):
    """A fresh TCP reader replaces an unowned session after cleanup cancellation."""
    closing = asyncio.Event()
    first, replacement = AsyncMock(), AsyncMock()
    for session in (first, replacement):
        session.failed = asyncio.Event()
        session.hevc, session.audio_codec = False, "L16/8000/1"
    replacement.hevc = True

    async def close():
        if first.close.await_count == 1:
            closing.set()
            await asyncio.Future()

    first.close.side_effect = close
    factory = AsyncMock(side_effect=[first, replacement])
    source = MediaSource(factory, lambda: None)
    server = RtspServer({"/camera": source})
    await server.start()
    writers = []
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writers.append(writer)
        request = f"DESCRIBE rtsp://127.0.0.1:{server.port}/camera RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode()
        writer.write(request)
        await writer.drain()
        assert b"200 OK" in await reader.readuntil(b"\r\n\r\n")
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(closing.wait(), 1)
        tasks = tuple(server.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert not source.consumers
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writers.append(writer)
        writer.write(request)
        await writer.drain()
        headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1)
        assert b"200 OK" in headers
        length = int(next(line.split(b":", 1)[1] for line in headers.split(b"\r\n")
                          if line.lower().startswith(b"content-length:")))
        body = await reader.readexactly(length)
        assert b"H265/90000" in body
        assert source.session is replacement
        assert factory.await_count == 2
        assert first.close.await_count == 2
    finally:
        for writer in writers:
            writer.close()
            await writer.wait_closed()
        await server.stop()
    assert not server.tasks
    assert source.session is None


async def test_runtime_selects_lan_for_34_wired_camera_offline_and_reuses_signaling(socket_enabled):
    data = entry_data(LOGIN)
    data["cameras"] = [{
        "camera_id": "cam34",
        "camera_name": "Baby Monitor",
        "local": {
            "host": "192.168.0.50",
            "version": "3.4",
            "local_key": KEY.decode(),
            "media_password": "secret",
            "schema": [
                {"id": 101, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
                {"id": 115, "code": "movement_detect_pic", "mode": "ro", "property": {"type": "raw"}},
            ],
        },
    }]
    runtime = MediaRuntime(AsyncMock(), data, Mock(), Mock())
    runtime.account.call = AsyncMock(side_effect=AssertionError("cloud must not be called for LAN 3.4"))
    await runtime.start()
    try:
        assert runtime.sources["cam34"]["transport"] == "lan"
        assert "cam34" in runtime.persistent_cameras
        runtime.account.call.assert_not_called()

        signaling = AsyncMock()
        signaling.host = "192.168.0.50"
        signaling.failed = asyncio.Event()
        signaling.initial_report = asyncio.Event()
        signaling.initial_report.set()
        signaling.values = {"101": True, "115": "alarm-b"}
        signaling.reports = asyncio.Queue()
        # Pre-snapshot queued alarms must be drained by status() so older alarms are not replayed live.
        signaling.reports.put_nowait({"115": "alarm-a"})
        signaling.reports.put_nowait({"115": "alarm-b"})

        with patch("custom_components.tuya_camera.media.runtime.LanSignaling", return_value=signaling) as ctor, \
             patch("custom_components.tuya_camera.media.runtime.resolve_host", return_value="192.168.0.50"):
            assert await runtime.local_request("cam34", "status") == {"dps": {"101": True, "115": "alarm-b"}}
            assert signaling.reports.empty()
            signaling.reports.put_nowait({"101": False})
            assert await runtime.local_request("cam34", "receive") == {"dps": {"101": False}}
            assert await runtime.local_request("cam34", "refresh") == {"dps": {}}
            signaling.query_dps.assert_awaited_once()
            assert await runtime.local_request("cam34", "set", index="101", value=False) == {"dps": {}}
            signaling.set_dp.assert_awaited_once_with("101", False)
            with pytest.raises(MediaError, match="inactive"):
                await runtime.local_request("cam34", "stats")

            media_session = AsyncMock()
            media_session.failed = asyncio.Event()
            with patch("custom_components.tuya_camera.media.runtime.LanSession", return_value=media_session) as ls:
                opened = await runtime._open(data["cameras"][0], True, Mock())
            assert opened is media_session
            ctor.assert_called_once()
            ls.assert_called_once()
            assert ls.call_args.kwargs["signaling"] is signaling
            media_session.start.assert_awaited_once()
    finally:
        await runtime.stop()
    signaling.close.assert_awaited_once()
    assert not runtime.signalings


async def test_camera_routes_native_audio_without_changing_ha_stream(hass):
    from custom_components.tuya_camera.camera import TuyaCamera

    entry = Mock()
    runtime = Mock()
    runtime.media.ready = True
    runtime.media.auth_required = False
    runtime.media.camera_status = {}
    runtime.media.direct_url = AsyncMock(return_value="rtsp://127.0.0.1:9999/cam")
    runtime.relays = {"cam": Mock(url="http://127.0.0.1:8888/cam.ts", active_processes=0)}
    entry.runtime_data = runtime
    camera = TuyaCamera(entry, {"camera_id": "cam", "camera_name": "Baby"})

    camera.hass = hass
    camera.entity_id = "camera.synthetic"
    relay_url = runtime.relays["cam"].url
    profile = {"transport": "lan", "persistent": True, "hevc": False, "audio_codec": "PCMU/8000/1"}
    runtime.media.sources = {"cam": profile}
    runtime.media.ready = False
    assert await camera.stream_source() is None
    assert await camera.async_create_stream() is None
    runtime.media.ready = True

    # Hold HA's preference lookup open while a direct consumer requests the URL.
    started = asyncio.Event()
    resume = asyncio.Event()
    settings = Mock()

    async def preferences(_hass, _entity_id):
        started.set()
        await resume.wait()
        return settings

    with patch("custom_components.tuya_camera.camera.get_dynamic_camera_stream_settings", preferences), \
         patch("custom_components.tuya_camera.camera.create_stream") as create:
        first = asyncio.create_task(camera.async_create_stream())
        await asyncio.wait_for(started.wait(), 2)
        second = asyncio.create_task(camera.async_create_stream())
        try:
            assert await camera.stream_source() == runtime.media.direct_url.return_value
        finally:
            resume.set()
        streams = await asyncio.gather(first, second)
        assert streams == [create.return_value, create.return_value]
        create.assert_called_once_with(hass, relay_url, options=camera.stream_options,
                                       dynamic_stream_settings=settings, stream_label=camera.entity_id)
        camera.stream.set_update_callback.assert_called_once_with(camera.async_write_ha_state)

    for attrs in ({"persistent": False}, {"transport": "cloud"}, {"hevc": True}, {"hevc": None},
                  {"audio_codec": "L16/8000/1"}, {"audio_codec": "PCMU/16000/1"}, {"audio_codec": ""}):
        runtime.media.sources["cam"] = {**profile, **attrs}
        assert await camera.stream_source() == relay_url
    runtime.media.sources["cam"] = {**profile, "audio_codec": "PCMA/8000/1"}
    assert await camera.stream_source() == runtime.media.direct_url.return_value
    assert await camera.async_create_stream() is streams[0]
    runtime.media.direct_url.return_value = None
    assert await camera.stream_source() == relay_url

    async def codec_changed(camera_id):
        runtime.media.sources[camera_id]["audio_codec"] = "L16/8000/1"
        return "rtsp://127.0.0.1:9999/cam"

    runtime.media.direct_url.side_effect = codec_changed
    assert await camera.stream_source() == relay_url


async def test_runtime_invalidates_shared_signaling_on_startup_timeout_and_suppresses_refresh(socket_enabled):
    data = entry_data(LOGIN)
    data["cameras"] = [{
        "camera_id": "cam34",
        "camera_name": "Baby Monitor",
        "local": {
            "host": "192.168.0.50",
            "version": "3.4",
            "local_key": KEY.decode(),
            "media_password": "secret",
            "schema": [
                {"id": 101, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
            ],
        },
    }]
    runtime = MediaRuntime(AsyncMock(), data, Mock(), Mock())
    await runtime.start()
    try:
        stale_signaling = AsyncMock()
        stale_signaling.host = "192.168.0.50"
        stale_signaling.failed = asyncio.Event()
        stale_signaling.initial_report = asyncio.Event()
        stale_signaling.initial_report.set()
        stale_signaling.values = {"101": True}

        fresh_signaling = AsyncMock()
        fresh_signaling.host = "192.168.0.50"
        fresh_signaling.failed = asyncio.Event()
        fresh_signaling.initial_report = asyncio.Event()
        fresh_signaling.initial_report.set()
        fresh_signaling.values = {"101": True}

        startup_entered = asyncio.Event()
        release_startup = asyncio.Event()

        async def slow_timeout():
            startup_entered.set()
            await release_startup.wait()
            raise TimeoutError("no answer")

        failing_session = AsyncMock()
        failing_session.failed = asyncio.Event()
        failing_session.start.side_effect = slow_timeout

        healthy_session = AsyncMock()
        healthy_session.failed = asyncio.Event()

        with patch("custom_components.tuya_camera.media.runtime.LanSignaling",
                   side_effect=[stale_signaling, fresh_signaling]) as sig_ctor, \
             patch("custom_components.tuya_camera.media.runtime.resolve_host", return_value="192.168.0.50"), \
             patch("custom_components.tuya_camera.media.runtime.LanSession",
                   side_effect=[failing_session, healthy_session]) as sess_ctor:
            open_task = asyncio.create_task(runtime._open(data["cameras"][0], True, Mock()))
            try:
                await asyncio.wait_for(startup_entered.wait(), 2)
                # Refresh must be suppressed while media startup is already in flight.
                assert await runtime.local_request("cam34", "refresh") == {"dps": {}}
                stale_signaling.query_dps.assert_not_awaited()
            finally:
                release_startup.set()
            with pytest.raises(MediaError):
                await open_task

            failing_session.close.assert_awaited_once()
            stale_signaling.close.assert_awaited_once()
            assert "cam34" not in runtime.signalings

            # Next open reconnects with fresh shared signaling instead of reusing the dead socket.
            opened = await runtime._open(data["cameras"][0], True, Mock())
            assert opened is healthy_session
            assert sig_ctor.call_count == 2
            assert sess_ctor.call_args.kwargs["signaling"] is fresh_signaling
            assert runtime.signalings["cam34"] is fresh_signaling

            # Once startup finished with no published session in MediaSource, idle refresh works again.
            assert await runtime.local_request("cam34", "refresh") == {"dps": {}}
            fresh_signaling.query_dps.assert_awaited_once()
    finally:
        await runtime.stop()
    fresh_signaling.close.assert_awaited_once()


async def test_runtime_rejects_signaling_failed_during_setup_and_keeps_empty_schema_on_demand(socket_enabled):
    data = entry_data(LOGIN)
    data["cameras"] = [
        {
            "camera_id": "cam34",
            "camera_name": "Wired",
            "local": {
                "host": "192.168.0.50",
                "version": "3.4",
                "local_key": KEY.decode(),
                "media_password": "secret",
                "schema": [{"id": 101, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}}],
            },
        },
        {
            "camera_id": "cam_empty",
            "camera_name": "Unknown Schema",
            "local": {
                "host": "192.168.0.51",
                "version": "3.3",
                "local_key": KEY.decode(),
                "media_password": "secret",
                "schema": [],
            },
        },
    ]
    data["cameras"].append({**data["cameras"][0], "camera_id": "legacy",
                            "local": {**data["cameras"][0]["local"], "version": "3.3"}})
    runtime = MediaRuntime(AsyncMock(), data, Mock(), Mock())
    await runtime.start()
    try:
        assert not runtime.sources["legacy"]["persistent"]
        assert "legacy" not in runtime.persistent_cameras
        assert "cam34" in runtime.persistent_cameras
        # Empty schema must not skip cloud-wake fallback.
        assert "cam_empty" not in runtime.persistent_cameras
        assert runtime.sources["cam_empty"]["persistent"] is False

        broken = AsyncMock()
        broken.host = "192.168.0.50"
        broken.failed = asyncio.Event()
        broken.initial_report = asyncio.Event()
        broken.start_io.side_effect = broken.failed.set
        broken.initial_report.set()

        with patch("custom_components.tuya_camera.media.runtime.LanSignaling", return_value=broken), \
             patch("custom_components.tuya_camera.media.runtime.resolve_host", return_value="192.168.0.50"), \
             pytest.raises(MediaError, match="unavailable"):
            await runtime.local_request("cam34", "status")
        broken.close.assert_awaited_once()
        assert "cam34" not in runtime.signalings
    finally:
        await runtime.stop()


async def test_runtime_marks_delayed_initial_report_and_retires_unresponsive_idle_refresh(
    socket_enabled, monkeypatch,
):
    import custom_components.tuya_camera.media.runtime as media_runtime

    monkeypatch.setattr(media_runtime, "IDLE_REFRESH_TIMEOUT", 0.05)
    data = entry_data(LOGIN)
    data["cameras"] = [{
        "camera_id": "cam34",
        "camera_name": "Wired",
        "local": {
            "host": "192.168.0.50",
            "version": "3.4",
            "local_key": KEY.decode(),
            "media_password": "secret",
            "schema": [
                {"id": 101, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
                {"id": 237, "code": "baby_cry_upload", "mode": "ro", "property": {"type": "string"}},
            ],
        },
    }]
    runtime = MediaRuntime(AsyncMock(), data, Mock(), Mock())
    await runtime.start()
    try:
        signaling = AsyncMock()
        signaling.host = "192.168.0.50"
        signaling.failed = asyncio.Event()
        signaling.initial_report = asyncio.Event()
        signaling.initial_report.set()
        signaling.dp_replies = 0
        signaling.dp_reply_event = asyncio.Event()
        signaling.values = {}
        signaling.reports = asyncio.Queue()

        calls = 0

        async def query_side_effect():
            nonlocal calls
            calls += 1
            if calls == 1:
                signaling.dp_replies += 1
                signaling.dp_reply_event.set()

        signaling.query_dps.side_effect = query_side_effect

        with patch("custom_components.tuya_camera.media.runtime.LanSignaling", return_value=signaling), \
             patch("custom_components.tuya_camera.media.runtime.resolve_host", return_value="192.168.0.50"):
            assert await runtime.local_request("cam34", "status") == {"dps": {}}
            # Delayed initial DP report must be flagged initial=True; subsequent reports are live.
            signaling.reports.put_nowait(({"237": "cached-cry"}, True))
            signaling.reports.put_nowait(({"237": "fresh-cry"}, False))
            assert await runtime.local_request("cam34", "receive") == {"dps": {"237": "cached-cry"}, "initial": True}
            assert await runtime.local_request("cam34", "receive") == {"dps": {"237": "fresh-cry"}}

            # A DP reply (even with unchanged values) counts as healthy.
            assert await runtime.local_request("cam34", "refresh") == {"dps": {}}
            # First missed refresh increments miss counter without closing.
            assert await runtime.local_request("cam34", "refresh") == {"dps": {}}
            # If media starts during a missed refresh wait, signaling must NOT be invalidated.
            refresh_task = asyncio.create_task(runtime.local_request("cam34", "refresh"))
            await asyncio.sleep(0.01)
            runtime._starting_media["cam34"] = 1
            assert await refresh_task == {"dps": {}}
            runtime._starting_media.pop("cam34", None)
            signaling.close.assert_not_awaited()
            # Two consecutive idle misses retire the dead signaling connection.
            assert await runtime.local_request("cam34", "refresh") == {"dps": {}}
            with pytest.raises(MediaError, match="timed out"):
                await runtime.local_request("cam34", "refresh")
        signaling.close.assert_awaited_once()
        assert "cam34" not in runtime.signalings
    finally:
        await runtime.stop()


async def test_media_stall_notifies_signal_waiters():
    session = LanSession({"local": {"host": "192.168.0.2", "local_key": KEY.decode()}}, "test", Mock())
    task = asyncio.get_running_loop().create_future()
    task.set_exception(TimeoutError())
    session._done(task)
    assert session.failed.is_set()
    assert session.signals.get_nowait() is None
    assert not session.signaling.dp_reply_event.is_set()


@pytest.mark.parametrize("silent", [False, True])
async def test_standby_command_after_cloud_wake_without_lan_video(silent):
    runtime = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    camera = {"camera_id": "cam", "local": {"version": "3.4", "host": "192.168.0.2"}}
    factory = AsyncMock(side_effect=AssertionError("No LAN playback for a setting"))
    runtime.media["cam"] = MediaSource(factory, Mock(), Mock())
    asleep, awake, wake = AsyncMock(), AsyncMock(), AsyncMock()
    if silent:
        asleep.usable_report.wait.side_effect = TimeoutError()
    else:
        asleep.connect.side_effect = OSError()
    awake.failed = asyncio.Event()
    awake.usable_report = asyncio.Event()
    awake.usable_report.set()
    awake.values = {"101": True}
    awake.reports = asyncio.Queue()
    wake.first_video = asyncio.Event()
    wake.first_video.set()
    ready, activity = asyncio.Event(), Mock()
    with patch("custom_components.tuya_camera.media.runtime.resolve_host", return_value="192.168.0.2"), \
         patch("custom_components.tuya_camera.media.runtime.LanSignaling", side_effect=[asleep, awake]), \
         patch("custom_components.tuya_camera.media.runtime.CloudSession", return_value=wake):
        task = asyncio.create_task(runtime.battery_control(camera, activity, ready.set))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            assert await runtime.local_request("cam", "status") == {"dps": {"101": True}}
            await runtime.local_request("cam", "set", index="101", value=False)
            awake.set_dp.assert_awaited_once_with("101", False)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    factory.assert_not_awaited()
    assert runtime.camera_status["cam"]["activity"] == {"control_cloud_wakes": 1}
    asleep.close.assert_awaited_once()
    awake.close.assert_awaited_once()
    wake.close.assert_awaited_once()
    activity.assert_called_with(False)
    assert not runtime.command_signalings
    assert not runtime.media["cam"].lock.locked()


async def test_battery_control_reuses_playback_socket():
    runtime = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    source = runtime.media["cam"] = MediaSource(AsyncMock(), Mock(), Mock())
    source.session = LanSession({"local": {"host": "192.168.0.2", "local_key": KEY.decode()}}, "test", Mock())
    source.session.set_dp = AsyncMock()
    ready = asyncio.Event()
    task = asyncio.create_task(runtime.battery_control({"camera_id": "cam"}, Mock(), ready.set))
    try:
        await asyncio.wait_for(ready.wait(), 2)
        await runtime.local_request("cam", "set", index="101", value=True)
        source.session.set_dp.assert_awaited_once_with("101", True)
    finally:
        source.session.signaling.failed.set()
        await asyncio.wait_for(task, 2)
    assert source.session._owns_signaling
    assert not source.lock.locked()


async def test_failed_offer_invalidates_battery_command_socket():
    runtime = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    shared = runtime.command_signalings["cam"] = AsyncMock()
    shared.host = "192.168.0.2"
    session = AsyncMock()
    session.start.side_effect = TimeoutError()
    with patch("custom_components.tuya_camera.media.runtime.LanSession", return_value=session), pytest.raises(MediaError):
        await runtime._open({"camera_id": "cam", "local": {}}, True, Mock())
    assert not runtime.command_signalings
    shared.close.assert_awaited_once()


async def test_persistent_playback_retries_lan_after_cloud_wake():
    runtime = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    camera = runtime.persistent_cameras["cam"] = {"camera_id": "cam", "local": {}}
    signaling, wake, session = AsyncMock(), AsyncMock(), AsyncMock()
    signaling.host = "192.168.0.2"
    runtime.ensure_signaling = AsyncMock(side_effect=[ConnectionRefusedError(), signaling])
    with patch("custom_components.tuya_camera.media.runtime.CloudSession", return_value=wake), \
         patch("custom_components.tuya_camera.media.runtime.LanSession", return_value=session):
        assert await runtime._open(camera, True, Mock()) is session
    wake.start.assert_awaited_once()
    wake.close.assert_awaited_once()
    session.start.assert_awaited_once()
    assert runtime.ensure_signaling.await_count == 2


async def test_camera_distinguishes_poll_recovery_from_image_requests():
    from custom_components.tuya_camera.camera import TuyaCamera

    media = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    media.ready = True
    relay = Mock(active_processes=0, snapshot=AsyncMock(return_value=b"jpeg"))
    entry = Mock()
    entry.runtime_data.media = media
    entry.runtime_data.relays = {"cam": relay}
    camera = TuyaCamera(entry, {"camera_id": "cam", "camera_name": "Camera"})
    await camera.async_update()
    relay.snapshot.assert_not_awaited()
    assert await camera.async_camera_image() == b"jpeg"
    previous = camera.extra_state_attributes
    media.state("cam", "error")
    await camera.async_update()
    media.state("cam", "standby")
    assert previous["media_activity"] == {"image_requests": 1}
    assert camera.extra_state_attributes["media_activity"] == {"image_requests": 1, "recovery_snapshots": 1}
    assert relay.snapshot.await_count == 2


@pytest.mark.parametrize("version", ["3.3", "3.4"])
async def test_battery_startup_requests_only_missing_read_only_scalars(version):
    from custom_components.tuya_camera.media.lan import LanSignaling

    schema = [
        {"id": 145, "code": "wireless_electricity", "mode": "ro", "property": {"type": "value"}},
        {"id": 2, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
        {"id": 3, "code": "movement_detect_pic", "mode": "ro", "property": {"type": "raw"}},
        {"id": 4, "code": "ptz_stop", "mode": "wo", "property": {"type": "bool"}},
        {"id": 5, "code": "wireless_powermode", "mode": "ro", "property": {"type": "enum"}},
    ]
    signaling = LanSignaling({"local": {"host": "127.0.0.1", "local_key": KEY.decode(),
                                       "schema": schema, "version": version}}, "user")
    signaling.send = AsyncMock()
    signaling.values["5"] = "0"
    # Even when missing, the writable indicator must not be queried.
    await signaling.request_missing_telemetry()
    signaling.values["145"] = 0
    await signaling.request_missing_telemetry()
    if version == "3.3":
        signaling.send.assert_not_awaited()
    else:
        signaling.send.assert_awaited_once_with(18, {"dpId": [145]})


async def test_battery_idle_error_waits_for_explicit_retry():
    from custom_components.tuya_camera.camera import TuyaCamera

    media = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    media.ready = True
    relay = Mock(active_processes=0, snapshot=AsyncMock(return_value=b"jpeg"), url="retry")
    entry = Mock()
    entry.runtime_data.media = media
    entry.runtime_data.relays = {"cam": relay}
    camera = TuyaCamera(entry, {"camera_id": "cam", "camera_name": "Camera",
                                "local": {"schema": [{"code": "wireless_electricity"}]}})
    media.state("cam", "error")
    for _ in range(3):
        await camera.async_update()
    relay.snapshot.assert_not_awaited()
    assert camera.available
    assert await camera.stream_source() == "retry"
    assert await camera.async_camera_image() == b"jpeg"
    relay.snapshot.assert_awaited_once()
    assert camera.extra_state_attributes["media_activity"] == {"image_requests": 1}
    media.auth_required = True
    assert not camera.available


@pytest.mark.parametrize("outcome", ["timeout", "reuse", "cancel"])
async def test_snapshot_wait_releases_lease_without_blocking_viewers(outcome, monkeypatch):
    from custom_components.tuya_camera.media import runtime as runtime_module

    media = MediaRuntime(AsyncMock(), entry_data(LOGIN), Mock(), Mock())
    session = LanSession({"local": {"host": "127.0.0.1", "local_key": KEY.decode()}}, "test", Mock())
    factory = AsyncMock(return_value=session)
    source = MediaSource(factory, Mock())
    waiting = asyncio.Event()

    async def finish(current):
        waiting.set()
        await media._finish_snapshot(current)

    source.finish_snapshot = finish
    connection = RtspConnection({}, Mock(), Mock())
    connection.source = source
    connection.queue = await source.acquire()
    connection.snapshot = source.video_seen = True
    connection.sender = asyncio.create_task(asyncio.sleep(10))
    connection.read_request = AsyncMock(side_effect=ConnectionError)
    if outcome == "timeout":
        monkeypatch.setattr(runtime_module, "SNAPSHOT_TELEMETRY_TIMEOUT", .05)
    task = asyncio.create_task(connection.run())
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        connection.writer.close.assert_called_once()
        if outcome == "reuse":
            viewer = await asyncio.wait_for(source.acquire(), 1)
            factory.assert_awaited_once()
            session.signaling.battery_received.set()
            await asyncio.wait_for(task, 1)
            assert source.consumers == {viewer}
            assert not session.failed.is_set()
            await source.release(viewer)
        elif outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await asyncio.wait_for(task, 1)
        assert not source.consumers
        assert source.session is None
        assert session.failed.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await source.stop()


async def test_snapshot_grace_releases_rtsp_capacity_but_remains_tracked(monkeypatch, socket_enabled):
    from custom_components.tuya_camera.media import rtsp

    monkeypatch.setattr(rtsp, "MAX_RTSP_CLIENTS", 1)
    session = AsyncMock()
    session.failed = asyncio.Event()
    session.hevc, session.audio_codec = False, "L16/8000/1"
    source = MediaSource(AsyncMock(return_value=session), Mock())
    waiting = asyncio.Event()

    async def finish(_session):
        waiting.set()
        await asyncio.Future()

    source.finish_snapshot = finish
    server = RtspServer({"/camera": source})
    await server.start()
    writers = []
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writers.append(writer)
        base = f"rtsp://127.0.0.1:{server.port}/camera"
        for seq, (method, suffix, header) in enumerate([
            ("DESCRIBE", "", "User-Agent: TuyaCameraSnapshot"),
            ("SETUP", "/video", "Transport: RTP/AVP/TCP;unicast;interleaved=0-1"),
            ("PLAY", "", "Range: npt=0.000-"),
        ], 1):
            writer.write(f"{method} {base}{suffix} RTSP/1.0\r\nCSeq: {seq}\r\n{header}\r\n\r\n".encode())
            await writer.drain()
            response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            assert b"200 OK" in response
            if method == "DESCRIBE":
                length = int(response.split(b"Content-Length: ")[1].split(b"\r")[0])
                await reader.readexactly(length)
        source.video_seen = True
        writer.close()
        await asyncio.wait_for(waiting.wait(), 2)
        assert len(server.tasks) == 1
        assert not server.clients
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writers.append(writer)
        writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
        await writer.drain()
        assert b"200 OK" in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
    finally:
        for writer in writers:
            writer.close()
        await server.stop()
    assert not server.tasks
    assert not server.clients
    session.close.assert_awaited_once()
