"""Account-scoped Python media sessions and private RTSP listener."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections import deque
from contextlib import suppress

from .cloud import CloudAccount, CloudSession, MediaAuthenticationError, MediaError
from .lan import SUPPORTED_LAN_VERSIONS, LanSession, LanSignaling, resolve_host
from .rtsp import MediaSource, RtspServer

SNAPSHOT_TELEMETRY_TIMEOUT = 3.0
IDLE_REFRESH_TIMEOUT = 5.0
MAX_MISSED_REFRESHES = 2
MAX_DRY_SESSIONS = 2
DRY_SESSION_PAUSE = 120.0


class MediaRuntime:
    """Own every socket/task; a failed camera can reconnect on the next request."""

    def __init__(self, session, data: dict, on_change, on_auth_required, on_audio_codec=None):
        self.data, self.on_change, self.on_auth_required = data, on_change, on_auth_required
        self.on_audio_codec = on_audio_codec
        self.ready = self.auth_required = False
        self.sources: dict = {}
        self.camera_status: dict = {}
        self.telemetry_handlers: dict = {}
        self.media: dict[str, MediaSource] = {}
        self.legacy_wired: dict[str, dict] = {}
        self.persistent_cameras: dict[str, dict] = {}
        self.signalings: dict[str, LanSignaling] = {}
        self.command_signalings: dict[str, LanSignaling] = {}
        self._signaling_locks: dict[str, asyncio.Lock] = {}
        self._starting_media: dict[str, int] = {}
        self._missed_refreshes: dict[str, int] = {}
        self.last_lan: dict[str, LanSession] = {}
        self.lan_history: dict[str, deque] = {}
        self._dry_sessions: dict[str, int] = {}
        self.server = None
        self._direct_lock = asyncio.Lock()
        self.direct_servers: dict[str, RtspServer] = {}
        self.configs = {}
        self.account = CloudAccount(session, data, self._reauth)

    def _reauth(self):
        self.auth_required = True
        self.on_auth_required()
        self.on_change()

    def count_activity(self, camera_id: str, event: str) -> None:
        """Count attempts locally without polling a device or emitting per-frame updates."""
        status = self.camera_status.setdefault(camera_id, {})
        counts = status.setdefault("activity", {})
        counts[event] = counts.get(event, 0) + 1

    def state(self, camera_id, state):
        previous = self.camera_status.get(camera_id, {})
        self.camera_status[camera_id] = {
            **previous,
            "state": state, "cloud_wakes": previous.get("cloud_wakes", 0) + (state == "waking_cloud"),
            "last_video": time.time() if state == "video" else previous.get("last_video")}
        self.on_change()

    async def start(self):
        for camera in self.data["cameras"]:
            cid = camera["camera_id"]
            local = camera.get("local", {})
            use_lan = bool(
                local.get("host")
                and local.get("version") in SUPPORTED_LAN_VERSIONS
                and local.get("media_password")
            )
            schema = local.get("schema", [])
            on_demand = not schema or any(item.get("code") == "wireless_electricity" for item in schema)
            # Legacy 3.3 frames have no session-bound replay protection.
            if use_lan and not on_demand and local.get("version") == "3.4":
                self.persistent_cameras[cid] = camera
                self._signaling_locks[cid] = asyncio.Lock()
            elif use_lan and not on_demand:
                self.legacy_wired[cid] = camera
            path = "/" + secrets.token_urlsafe(24)
            hevc = False
            if not use_lan:
                config = await self.account.call("smartlife.m.rtc.config.get", {"devId": cid})
                self.configs[cid] = config
                skill = config.get("skill") or {}
                if isinstance(skill, str):
                    skill = json.loads(skill)
                video = max(skill.get("videos", []), key=lambda v: v.get("width", 0) * v.get("height", 0), default={})
                hevc = video.get("codecType") == 4
            self.sources[cid] = {
                "path": path, "hevc": hevc, "transport": "lan" if use_lan else "cloud",
                "persistent": cid in self.persistent_cameras,
                "audio_codec": local.get("audio_codec", ""),
            }
            self.media[cid] = MediaSource(
                lambda packet, c=camera, lan=use_lan: self._open(c, lan, packet),
                lambda camera_id=cid: self.state(camera_id, "video"),
                lambda failed, camera_id=cid: self.state(camera_id, "error" if failed else "standby"))
            if use_lan and local.get("version") == "3.3" and any(
                dp.get("code") == "wireless_electricity" for dp in schema
            ):
                self.media[cid].finish_snapshot = self._finish_snapshot
        self.server = RtspServer({self.sources[cid]["path"]: source for cid, source in self.media.items()})
        await self.server.start()
        self.ready = True
        self.on_change()

    async def _finish_snapshot(self, session: LanSession) -> None:
        """Wait for a pushed battery reading without sending another query."""
        if session.failed.is_set():
            return
        with suppress(TimeoutError):
            async with asyncio.timeout(SNAPSHOT_TELEMETRY_TIMEOUT):
                await session.signaling.battery_received.wait()

    async def ensure_signaling(self, camera_id: str) -> LanSignaling:
        """Keep one shared TCP 6668 connection for always-on LAN cameras."""
        camera = self.persistent_cameras[camera_id]
        lock = self._signaling_locks.setdefault(camera_id, asyncio.Lock())
        async with lock:
            existing = self.signalings.get(camera_id)
            if existing is not None and not existing.failed.is_set():
                return existing
            if existing is not None:
                await existing.close()
                self.signalings.pop(camera_id, None)
            host = await asyncio.to_thread(resolve_host, camera["local"])
            resolved = {**camera, "local": {**camera["local"], "host": host}}
            signaling = LanSignaling(resolved, self.data["uid"])
            try:
                await signaling.connect()
                await signaling.start_io()
                with suppress(TimeoutError):
                    await asyncio.wait_for(signaling.initial_report.wait(), 2)
                if signaling.failed.is_set():
                    raise ConnectionError("LAN signaling closed during setup")
            except BaseException:
                await signaling.close()
                raise
            self.signalings[camera_id] = signaling
            self._missed_refreshes.pop(camera_id, None)
            return signaling

    async def _invalidate_signaling(self, camera_id: str, signaling: LanSignaling) -> None:
        lock = self._signaling_locks.setdefault(camera_id, asyncio.Lock())
        async with lock:
            if self.signalings.get(camera_id) is signaling:
                self.signalings.pop(camera_id, None)
            self._missed_refreshes.pop(camera_id, None)
            await signaling.close()

    def _audio_codec_detected(self, camera_id: str, codec: str) -> None:
        source = self.sources.get(camera_id)
        if source is None or source.get("audio_codec") == codec:
            return
        source["audio_codec"] = codec
        if camera_id in self.persistent_cameras:
            cam = self.persistent_cameras[camera_id]
            self.persistent_cameras[camera_id] = {**cam, "local": {**cam["local"], "audio_codec": codec}}
        if self.on_audio_codec:
            self.on_audio_codec(camera_id, codec)

    def source_url(self, camera_id):
        return f"rtsp://127.0.0.1:{self.server.port}{self.sources[camera_id]['path']}"

    async def direct_url(self, camera_id: str) -> str | None:
        """Bind only for eligible viewers. Leave the relay usable on failure."""
        async with self._direct_lock:
            if not self.ready or camera_id not in self.persistent_cameras:
                return None
            server = self.direct_servers.get(camera_id)
            if server is None:
                path = "/" + secrets.token_urlsafe(24)
                server = RtspServer({path: self.media[camera_id]}, direct=True)
                try:
                    await server.start()
                except OSError:
                    return None
                self.direct_servers[camera_id] = server
                self.sources[camera_id]["direct_path"] = path
            if not self.ready or not server.available:
                return None
            return f"rtsp://127.0.0.1:{server.port}{self.sources[camera_id]['direct_path']}"

    def _lan_session(self, camera, packet, signaling=None):
        cid = camera["camera_id"]
        local = dict(camera["local"])
        if signaling is not None:
            local["host"] = signaling.host
        if codec := self.sources.get(cid, {}).get("audio_codec"):
            local["audio_codec"] = codec
        session = LanSession(
            {**camera, "local": local}, self.data["uid"], packet, signaling=signaling,
            on_audio_codec=lambda detected: self._audio_codec_detected(cid, detected),
        )
        self.last_lan[cid] = session
        self.lan_history.setdefault(cid, deque(maxlen=12)).append((session.trace, session.stats))
        return session

    def _check_pause(self, cid: str) -> None:
        """Stop retrying a camera that keeps accepting sessions without sending video.

        Repeated sessions can leave these cameras refusing every client until a power cycle.
        """
        last = self.last_lan.get(cid)
        if last is None:
            return
        if last.stats["Video"] or last.phase != "media":
            self._dry_sessions.pop(cid, None)
            return
        if not last.trace.get("counted"):
            last.trace["counted"] = True
            self._dry_sessions[cid] = self._dry_sessions.get(cid, 0) + 1
        if self._dry_sessions.get(cid, 0) >= MAX_DRY_SESSIONS and time.monotonic() - last.epoch < DRY_SESSION_PAUSE:
            raise MediaError("Paused after sessions without video")

    async def _open(self, camera, lan, packet):
        cid = camera["camera_id"]
        if lan:
            self._check_pause(cid)
        session = None
        signaling = None
        broker = wake = None
        previous_state = self.camera_status.get(cid, {}).get("state", "standby")
        self.count_activity(cid, "media_starts")
        self._starting_media[cid] = self._starting_media.get(cid, 0) + 1
        try:
            async with asyncio.timeout(65):
                if lan and cid in self.persistent_cameras:
                    self.state(cid, "connecting_lan")
                    try:
                        signaling = await self.ensure_signaling(cid)
                    except OSError:
                        self.state(cid, "wake_media")
                        wake = CloudSession(self.account, camera, lambda *_: None)
                        await wake.start()
                        await asyncio.wait_for(wake.first_video.wait(), 20)
                        signaling = await self.ensure_signaling(cid)
                    session = self._lan_session(camera, packet, signaling)
                    await session.start()
                elif lan and cid in self.command_signalings:
                    signaling = self.command_signalings[cid]
                    session = self._lan_session(camera, packet, signaling)
                    await session.start()
                elif lan:
                    host = await asyncio.to_thread(resolve_host, camera["local"])
                    camera = {**camera, "local": {**camera["local"], "host": host}}
                    self.state(cid, "connecting_lan")
                    session = self._lan_session(camera, packet)
                    try:
                        await session.connect()
                    except OSError:
                        await session.close()
                        self.state(cid, "waking_cloud")
                        self.state(cid, "wake_mqtt")
                        broker = await self.account.broker()
                        await broker.wake(camera)
                        end = time.monotonic() + 12
                        while True:
                            session = self._lan_session(camera, packet)
                            try:
                                await session.connect()
                                break
                            except OSError:
                                await session.close()
                                if time.monotonic() >= end:
                                    self.state(cid, "wake_media")
                                    wake = CloudSession(self.account, camera, lambda *_: None)
                                    await wake.start()
                                    await asyncio.wait_for(wake.first_video.wait(), 20)
                                    session = self._lan_session(camera, packet)
                                    await session.connect()
                                    await wake.close()
                                    wake = None
                                    break
                                await asyncio.sleep(.3)
                    self.state(cid, "connecting_lan")
                    await session.start()
                    # A snapshot can release the socket before the LAN worker polls it.
                    if handler := self.telemetry_handlers.get(cid):
                        handler(session.values)
                        if session.signaling.version == "3.3":
                            session.signaling.on_battery = handler
                    if broker:
                        owner, broker = broker, None
                        async def finish_wake():
                            try:
                                await asyncio.sleep(10)
                            finally:
                                await owner.close()
                        session.task(finish_wake())
                else:
                    session = CloudSession(self.account, camera, packet, self.configs.get(cid))
                    await session.start()
                    self.sources[cid]["hevc"] = session.hevc
            return session
        except BaseException as err:
            if session:
                await session.close()
            if isinstance(err, asyncio.CancelledError) and cid in self.persistent_cameras:
                # A viewer can leave before the shared LAN session has started.
                self.state(cid, previous_state)
                raise
            if signaling is not None and not isinstance(err, asyncio.CancelledError):
                if self.command_signalings.get(cid) is signaling:
                    self.command_signalings.pop(cid)
                await self._invalidate_signaling(cid, signaling)
            self.state(cid, "error")
            if isinstance(err, (asyncio.CancelledError, MediaAuthenticationError)):
                raise
            raise MediaError("The camera media connection failed") from None
        finally:
            remaining = self._starting_media.get(cid, 0) - 1
            if remaining > 0:
                self._starting_media[cid] = remaining
            else:
                self._starting_media.pop(cid, None)
            if wake:
                await wake.close()
            if broker:
                # Keep the wake connection alive until LAN negotiation has completed.
                await broker.close()

    @staticmethod
    async def _start_control(signaling):
        await signaling.connect()
        await signaling.start_io()
        await asyncio.wait_for(signaling.usable_report.wait(), 10)
        if signaling.failed.is_set():
            raise ConnectionError("LAN command session closed")

    async def battery_control(self, camera, activity, ready):
        """Reserve the LAN socket for a standby command without starting LAN video."""
        cid = camera["camera_id"]
        source = self.media[cid]
        signaling = wake = None
        try:
            async with asyncio.timeout(60):
                async with source.lock:
                    if source.session is not None:
                        signaling = source.session.signaling
                        source.session.set_command_lease(True)
                    else:
                        host = await asyncio.to_thread(resolve_host, camera["local"])
                        resolved = {**camera, "local": {**camera["local"], "host": host}}
                        signaling = LanSignaling(resolved, self.data["uid"])
                        try:
                            await self._start_control(signaling)
                        except OSError:
                            await signaling.close()
                            self.count_activity(cid, "control_cloud_wakes")
                            wake = CloudSession(self.account, camera, lambda *_: None)
                            await wake.start()
                            await asyncio.wait_for(wake.first_video.wait(), 20)
                            signaling = LanSignaling(resolved, self.data["uid"])
                            await self._start_control(signaling)
                    self.command_signalings[cid] = signaling
                activity(True)
                try:
                    ready()
                    await signaling.failed.wait()
                finally:
                    activity(False)
        finally:
            try:
                if signaling is not None:
                    async with source.lock:
                        if self.command_signalings.get(cid) is signaling:
                            self.command_signalings.pop(cid)
                        if source.session is not None and source.session.signaling is signaling:
                            source.session.set_command_lease(False)
                        else:
                            await signaling.close()
            finally:
                if wake:
                    await wake.close()

    async def _legacy_request(self, camera, operation, payload):
        """Use a short-lived 3.3 socket while the media source lock is held."""
        host = await asyncio.to_thread(resolve_host, camera["local"])
        resolved = {**camera, "local": {**camera["local"], "host": host}}
        signaling = LanSignaling(resolved, self.data["uid"])
        try:
            async with asyncio.timeout(8):
                await self._start_control(signaling)
                # Some devices split the initial snapshot across several pushes.
                # Drain before writing so startup reports cannot confirm a write.
                with suppress(TimeoutError):
                    async with asyncio.timeout(1):
                        while True:
                            async with asyncio.timeout(.2):
                                await signaling.reports.get()
                if operation == "set":
                    index = payload["index"]
                    await signaling.set_dp(index, payload["value"])
                    if any(str(dp["id"]) == index and dp.get("mode") == "wo"
                           for dp in camera["local"]["schema"]):
                        return {"dps": {}}
                    await signaling.query_dps()
                    while True:
                        report, _ = await signaling.reports.get()
                        if report.get(index) == payload["value"]:
                            return {"dps": report}
                return {"dps": dict(signaling.values)}
        except (OSError, ValueError):
            raise MediaError("Local signaling is unavailable") from None
        finally:
            await signaling.close()

    async def local_request(self, camera_id, operation, **payload):
        source = self.media.get(camera_id)
        if camera_id in self.legacy_wired and source and source.session is None:
            if operation == "receive":
                await asyncio.sleep(.1)
                return {"dps": {}}
            if operation in ("status", "refresh", "set"):
                async with source.lock:
                    if source.session is None:
                        return await self._legacy_request(self.legacy_wired[camera_id], operation, payload)
        session = source.session if source else None
        active_session = (
            session if session is not None and isinstance(session, LanSession) and not session.failed.is_set() else None
        )
        if operation == "stats":
            # Keep the last attempt readable after its viewer has gone.
            last = active_session or self.last_lan.get(camera_id)
            if last is None:
                raise MediaError("Local media is inactive")
            return {"dps": {"active": active_session is not None, "phase": last.phase,
                            **last.stats, "trace": last.trace}}
        target = active_session or self.command_signalings.get(camera_id)
        if target is None and camera_id in self.persistent_cameras:
            if operation == "status":
                try:
                    target = await self.ensure_signaling(camera_id)
                except (OSError, ValueError):
                    raise MediaError("Local signaling is unavailable") from None
            else:
                existing = self.signalings.get(camera_id)
                if existing is not None and not existing.failed.is_set():
                    target = existing
        if target is None:
            raise MediaError("Local media is inactive")
        if operation == "status":
            while not target.reports.empty():
                item = target.reports.get_nowait()
                if isinstance(item, tuple) and item[1]:
                    # Leave reports after the initial reply for live delivery.
                    return {"dps": item[0]}
            return {"dps": dict(target.values)}
        if operation == "refresh":
            if active_session is None and not self._starting_media.get(camera_id):
                reply_event = getattr(target, "dp_reply_event", None)
                before = getattr(target, "dp_replies", 0)
                if isinstance(reply_event, asyncio.Event):
                    reply_event.clear()
                await target.query_dps()
                if isinstance(reply_event, asyncio.Event):
                    replied = False
                    with suppress(TimeoutError):
                        async with asyncio.timeout(IDLE_REFRESH_TIMEOUT):
                            while getattr(target, "dp_replies", 0) == before and not target.failed.is_set():
                                await reply_event.wait()
                                reply_event.clear()
                            replied = getattr(target, "dp_replies", 0) > before and not target.failed.is_set()
                    current_session = source.session if source else None
                    media_busy = bool(self._starting_media.get(camera_id)) or (
                        current_session is not None
                        and isinstance(current_session, LanSession)
                        and not current_session.failed.is_set()
                    )
                    if replied or media_busy:
                        self._missed_refreshes.pop(camera_id, None)
                    else:
                        missed = self._missed_refreshes.get(camera_id, 0) + 1
                        self._missed_refreshes[camera_id] = missed
                        if missed >= MAX_MISSED_REFRESHES or target.failed.is_set():
                            self._missed_refreshes.pop(camera_id, None)
                            await self._invalidate_signaling(camera_id, target)
                            raise MediaError("Local signaling timed out")
            return {"dps": {}}
        if operation == "receive":
            with suppress(TimeoutError):
                item = await asyncio.wait_for(target.reports.get(), .1)
                if isinstance(item, tuple):
                    dps, is_initial = item
                    return {"dps": dps, **({"initial": True} if is_initial else {})}
                return {"dps": item}
            if target.failed.is_set():
                raise MediaError("Local media is inactive")
            return {"dps": {}}
        if operation == "set":
            await target.set_dp(payload["index"], payload["value"])
            return {"dps": {}}
        raise MediaError("Unsupported local operation")

    async def stop(self):
        self.ready = False
        async with self._direct_lock:
            await asyncio.gather(*(server.stop() for server in self.direct_servers.values()))
            self.direct_servers.clear()
        if self.server:
            await self.server.stop()
            self.server = None
        signalings = list(self.signalings.values())
        self.signalings.clear()
        await asyncio.gather(*(signaling.close() for signaling in signalings), return_exceptions=True)
        self.on_change()
