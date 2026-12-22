#!/usr/bin/env python3
"""Receive actual H.264 and Opus or G.711 from a synthetic go2rtc endpoint (test tooling)."""
from __future__ import annotations

import argparse
import asyncio
from unittest.mock import patch

import aiohttp
from aioice import Connection
from aiortc import RTCConfiguration, RTCPeerConnection, RTCRtpReceiver, RTCSessionDescription, rtcicetransport
from aiortc.sdp import SessionDescription

MAX_ANSWER_SIZE = 256 * 1024


class ProbePeer(RTCPeerConnection):
    """Own the pinned peer's background negotiation tasks until close completes."""

    def __init__(self, configuration):
        self._negotiations: set[asyncio.Task] = set()
        super().__init__(configuration)

    def _RTCPeerConnection__connect(self):
        # aiortc schedules this private hook with ensure_future. Returning an
        # already-owned task also covers close before its coroutine first runs.
        task = asyncio.create_task(super()._RTCPeerConnection__connect())
        self._negotiations.add(task)
        return task

    async def close(self):
        """Cancel and join negotiation before closing its ICE/DTLS transports."""
        tasks = tuple(task for task in self._negotiations if task is not asyncio.current_task())
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._negotiations.clear()
            await super().close()


class LoopbackConnection(Connection):
    """Bind only loopback and reject external STUN before peer-reflexive learning."""

    async def get_component_candidates(self, component, addresses, timeout=5):
        """Ignore interface enumeration for this local synthetic test process."""
        return await super().get_component_candidates(component, ["127.0.0.1"], timeout)

    def request_received(self, message, addr, protocol):
        """Drop external sources before authentication, replies or learned checks."""
        if addr[0] == "127.0.0.1":
            super().request_received(message, addr, protocol)


def add_receivers(peer, audio_codec="opus"):
    """Create the pinned aiortc gatherers with the probe's loopback-only factory."""
    # This synchronous scope restores the factory before any coroutine can run.
    # The resulting connections retain their guard throughout peer negotiation.
    with patch.object(rtcicetransport, "Connection", LoopbackConnection):
        for kind, codec in (("video", "video/H264"), ("audio", f"audio/{audio_codec}")):
            transceiver = peer.addTransceiver(kind, direction="recvonly")
            transceiver.setCodecPreferences([c for c in RTCRtpReceiver.getCapabilities(kind).codecs if c.mimeType == codec])


def loopback_answer(sdp: str) -> RTCSessionDescription:
    """Reject remote and mDNS ICE targets before aiortc can contact or resolve them."""
    description = SessionDescription.parse(sdp)
    for media in description.media:
        for candidate in media.ice_candidates:
            if candidate.ip != "127.0.0.1" or candidate.relatedAddress not in (None, "127.0.0.1"):
                raise ValueError("The synthetic WebRTC answer must use IPv4 loopback ICE candidates")
    return RTCSessionDescription(sdp=sdp, type="answer")


async def run(port: int, audio_codec: str = "opus"):
    """Receive synthetic media from the fixed local go2rtc camera route."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("The synthetic WebRTC API port must be between 1 and 65535")
    endpoint = f"http://127.0.0.1:{port}/api/webrtc?src=camera"
    peer = ProbePeer(RTCConfiguration(iceServers=[]))
    seen = set()
    ready = asyncio.Event()
    tasks = []

    async def receive(track):
        for _ in range(10):
            await track.recv()
        seen.add(track.kind)
        if len(seen) == 2:
            ready.set()

    peer.on("track", lambda track: tasks.append(asyncio.create_task(receive(track))))
    try:
        add_receivers(peer, audio_codec)
        await peer.setLocalDescription(await peer.createOffer())
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35), trust_env=False) as session, session.post(
            endpoint, data=peer.localDescription.sdp, headers={"Content-Type": "application/sdp"},
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            if 300 <= response.status < 400:
                raise ValueError("The synthetic WebRTC endpoint returned a redirect")
            try:
                answer = await response.content.readexactly(MAX_ANSWER_SIZE + 1)
            except asyncio.IncompleteReadError as error:
                answer = error.partial
            else:
                raise ValueError("The synthetic WebRTC answer exceeds the size limit")
            await peer.setRemoteDescription(loopback_answer(answer.decode("utf-8")))
        await asyncio.wait_for(ready.wait(), 25)
        label = "Opus" if audio_codec == "opus" else audio_codec
        print(f"Received H.264 video and {label} audio via WebRTC")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await peer.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int, help="Local synthetic go2rtc API port")
    parser.add_argument("--audio", choices=("opus", "PCMU", "PCMA"), default="opus")
    args = parser.parse_args()
    asyncio.run(run(args.port, args.audio))
