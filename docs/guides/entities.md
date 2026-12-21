# Entities and LAN controls

[Documentation index](../README.md)

## Camera entities

Each supported camera provides live video and fresh JPEG snapshots through HA's
native media components. Audio reception depends on the camera codec; talkback
is not exposed. PTZ buttons are exposed over LAN when the camera schema declares
writable `ptz_control` or `ptz_stop` functions. See [compatibility](compatibility.md).

## Settings and readings

The integration provisions camera metadata through the account setup. Settings
and readings then use the camera's local encrypted connection, without cloud
fallback for status, commands or alarms. Reconfigure the account if re-pairing
changes the local key; keys and manual device IDs are not user setup fields.

An entity is created only after the camera reports a valid value for a recognized
schema function. Types, permissions, choices, limits and scales follow that
schema. A declaration alone does not establish a working feature. Previously
created entities without valid observations are disabled while their IDs and
customizations are preserved; later valid reports allow discovery. User-disabled
entities stay disabled.

Depending on the camera's reported capabilities, entities can include:

- Switches for detection settings (including cry detection), temperature alarms,
  lullaby playback, privacy, recording, indicators, image flip, overlays, motion
  tracking, zones and keeping the device awake.
- Selects for night vision, sensitivity, recording, anti-flicker, operating modes
  and lullaby controls.
- Numbers for PIR sensitivity, volume, low-battery threshold, temperature alarm
  thresholds and alarm interval.
- Sensors for temperature, humidity, battery, power source, SD-card state,
  formatting progress and cry translation diagnostics.
- Binary sensors for LAN connection and fresh motion, sound and cry reports.
- Buttons for stateless LAN PTZ actions (`ptz_control` directions and `ptz_stop`)
  when declared writable in the camera schema.

SD formatting, factory reset and unidentified raw alarm commands are not exposed.
A vendor-specific enum is not interpreted as motion without supported semantics.

## Detection events

Fresh local motion, sound and cry reports produce ten-second pulses; initial
cached reports do not. Repeated reports are deduplicated. Event entities on
battery cameras are disabled by default because they cannot receive continuously
while the camera sleeps. They can be enabled for live-session use.

## Battery cameras and standby

Snapshots, video and settings share a managed media session. A setting command
can temporarily open video to wake the camera before confirming the new value.
This uses the existing media path and can still need Tuya cloud signaling.
Concurrent commands share that wake operation and are serialized. A fresh
matching camera report is required to confirm each setting.

On a fresh 3.4 battery-camera LAN connection, the integration requests missing
readable settings and sensor values once before starting video. On 3.3 it relies
on startup reports because extra queries can disrupt video. After returning a
snapshot on 3.3, the integration keeps the same connection open for up to three
seconds if the battery reading is still missing. A viewer can reuse it during
that time. Check `last_observed` because the camera may omit the reading.

Battery cameras skip automatic recovery snapshots after a media error. The next
image or stream request can retry, including requests from dashboard previews.

Standby performs no LAN discovery, polling or heartbeat. Last valid readings
remain available with their original `last_observed` timestamp and
`connection_active: false`; the LAN connection sensor turns off. Restored values
are not fresh command confirmations. Settings cannot be continuously monitored
on a sleeping camera. Frequent snapshots, control writes or live viewing can
affect battery endurance, which has not been measured.

See [architecture](../reference/architecture.md) for session ownership and
[security](../reference/security.md) for credential storage.

## Checking for unexpected camera activity

Compare the camera's `media_activity` attribute before and after a quiet period.
Counters start at zero (omitted until first use) and reset when the integration
reloads. Reading the attribute does not request an image.

- `image_requests` counts requests for a fresh image, including dashboard previews.
- `recovery_snapshots` counts automatic image probes after a media error or stall.
- `media_starts` counts attempts to open a shared media session. Several consumers
  can use one session.
- `control_cloud_wakes` counts cloud wake attempts when a LAN setting command
  cannot establish direct contact. The separate `cloud_wakes` attribute counts
  media wake attempts through MQTT.

One request can increment several counters. They measure attempts, not confirmed
physical wake-ups. Standby describes the integration's connection, not the
camera's power state. Check `last_observed` on battery readings before comparing
them. A restored reading can be older than its Home Assistant state change.
