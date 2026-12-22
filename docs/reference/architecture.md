# Architecture

[Documentation index](../README.md)

## Account and media ownership

All camera protocols run as Python tasks inside `custom_components/tuya_camera`.
`api.py` and the vendored mobile client handle account login and provisioning.
`media/runtime.py` owns account-scoped camera sessions and private RTSP listeners.
Sessions are started on demand, shared among consumers and closed after the last
consumer leaves, with a bounded shutdown grace.

For supported protocol-3.3 and protocol-3.4 devices, `media/lan.py` owns
signaling and encrypted LAN media. `media/kcp.py` provides bounded message
reassembly, ordering and retransmission. Always-on protocol-3.4 LAN cameras keep one shared
persistent TCP 6668 signaling connection reused across DP controls and media
sessions. Battery cameras and legacy 3.3 cameras open it on demand.
Outside playback, wired 3.3 cameras use short connections for status and
settings. Live event delivery on these cameras requires an active session.
A cloud wake can precede a LAN retry without changing the playback transport. The entity adapter in `lan.py`
shares that signaling session for camera reports and allowlisted controls. Other
profiles use TinyTuya for controls. Periodic status refreshes are skipped while
media is active and must not interrupt a shared media session.

Cloud media uses `media/cloud.py`, the mobile API, MQTT and aiortc. H.264 RTP
uses a narrowly isolated receiver hook; the H.265 path uses Tuya's data channel.
A LAN authentication/negotiation failure does not silently select cloud video.
Cloud signaling can still be needed to wake a sleeping camera.

## Playback

`media/rtsp.py` serves RTP over RTSP/TCP on loopback with random paths, ephemeral
ports, bounded reader queues, detected audio codecs (`PCMU`/`PCMA`/`L16`), and
`sprop-parameter-sets` when H.264 parameters are available. `media/h264.py`
conservatively lowers overstated H.264 Main Level 5.1 SPS headers to 3.1 for
supported 720p layouts without re-encoding so strict WebRTC decoders accept the
stream. Stalled readers are disconnected.

For persistent LAN cameras with H.264 and known mono PCMU or PCMA at 8 kHz,
`stream_source()` gives WebRTC providers and other direct consumers the private
RTSP source. The first eligible request opens a separate loopback listener for
that camera. Up to eight pending connections have five seconds each to send
a DESCRIBE with the correct path before claiming one of four viewing slots.
Once the camera is ready, a direct reader has ten seconds to start playback.
A failed camera session closes direct connections even before PLAY, so an
idle reader cannot block recovery for snapshots or recordings.
If binding fails or either limit is reached, new source lookups return the
relay URL. A URL does not reserve a slot. Within the handshake deadline, a
valid DESCRIBE can wait up to one second for a viewer to leave before the
server responds with 503. Disconnecting during LAN startup restores the
previous camera state. Snapshots, recordings and HLS use an independent
internal listener.

Other profiles and unknown codecs use the FFmpeg relay. If a camera switches
to L16 after a direct URL was issued, new source lookups select the relay.
Readers reusing that URL receive PCMU for L16. If audio changes during playback,
the direct reader keeps its negotiated G.711 format through sample conversion.
Matching G.711 packets pass through unchanged.

Home Assistant's HLS and recording worker drops G.711 audio. The camera's
`async_create_stream()` therefore always uses the AAC relay and shares one
Stream per entity. The relay and direct RTSP readers share the camera session.
`transcoder.py` runs HA's FFmpeg on demand, copying H.264 or converting H.265
to H.264 at 720p / 15 fps. Snapshots are fresh JPEG frames.

## Dependencies and compatibility

The integration manifest is authoritative for runtime dependency versions.
The vendored mobile client handles account API access; TinyTuya handles relevant
local-control profiles, Paho MQTT handles signaling, and aiortc/aioice handle
WebRTC. HA provides FFmpeg, Stream and the audioop-lts G.711 conversion routines.

The aiortc requirement is pinned to an immutable upstream commit for PyAV
compatibility. Installation requires GitHub and Python package-index access;
HA may recheck URL requirements at startup. Do not downgrade HA's own packages
or bypass dependency constraints. Changes to that pin or the RTP adapter require
fresh dependency resolution and synthetic H.264/H.265 peer/media tests.

## Lifecycle

Unload and removal cancel owned tasks, close sockets/listeners and terminate
FFmpeg process groups. Media failure closes affected readers; the next request
creates a new session. Last-reader cleanup completes even when the caller is
cancelled, so a new request cannot reuse a closing session. Authentication
failures request UI reauthentication.

Battery observations retain original timestamps in standby. Connection status
must distinguish a ready service from actual camera reachability. Keep queues,
retries and cleanup bounded, and keep blocking work off the HA event loop.
See [security](security.md) and [testing](../development/testing.md).
