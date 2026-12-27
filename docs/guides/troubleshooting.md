# Troubleshooting

Start with the integration entry and the camera's HA state. Share HA/integration
versions, host architecture, app and retail camera model in an issue. The
integration's diagnostics deliberately omit account/session fields and IDs;
review any attachment before publishing it.

## Integration does not appear after download

Restart HA and search for **Tuya Camera** in Devices & services. For a
manual install, confirm `manifest.json` is directly inside
`custom_components/tuya_camera/`. Check the minimum HA version.

## Python dependency installation fails

Check the HA package-install error and access to GitHub/Python package indexes. The manifest pins an upstream
aiortc commit compatible with the declared HA environment. Do not downgrade
HA's PyAV or bypass its constraints. Include the sanitized dependency error and HA version in a report.
See [dependency details](../reference/architecture.md#dependencies-and-compatibility).

## Login fails or finds no cameras

Choose the same app and region (or country calling code) used by the mobile
account. Confirm the account can see the camera in that app. Tuya Smart and
Smart Life are separate app namespaces; OEM-branded apps are not supported by
this login flow.

For QR code login, approve the prompt in the mobile app before clicking Submit.
If the QR code expires, submit again to generate a fresh code. For password
login, account lock, expired public app profiles, MFA and captcha can block
login. Completing a challenge in the mobile app does not guarantee that this
integration will be accepted. Avoid repeated login attempts on a
locked/challenged account. Use Reconfigure to refresh the camera list with the
existing account.

## A discovered camera has no video

Discovery only proves that the account lists the device. Confirm it is online
in the mobile app, then wait for wake-up/connection establishment. Check Tuya
connectivity and that this model supports mobile WebRTC.

`connection_status: standby` means the Python media service is ready; it does not prove the
camera is reachable. `video` and `last_video_received` report actual received
packets. `disconnected`/unavailable indicates a Python media task or session failure.
An old timestamp while idle is not a current connectivity test.

## First snapshot fails after startup or reload

Home Assistant limits camera image requests to ten seconds. A cold battery
camera can take longer to wake and establish its Tuya connection, so the first
image may fail even when live video works. Open live video, wait for actual
playback and retry the image. An old cached image is not used to hide a
disconnected camera.

## Video opens without sound

Enable audio in the HA player and check the phone/browser's sound settings.
Include the camera's advertised codec if known, without raw captures or URLs.
Some codecs/firmware are not supported. Live sound reception does not mean
speaker/talkback support; two-way audio is not exposed.

## High CPU or multiple FFmpeg processes

H.265 requires software H.264 conversion. Independent streaming consumers can
start additional FFmpeg processes; native HLS viewers normally share a stream.
Snapshots also launch a short-lived decoder. Test one viewer before adding
multiple dashboards/consumers to isolate the load.
`active_media_processes` is an operational count, not an error by itself.

## Recovery and expired sessions

A failed media session closes its affected readers; the next media request
creates a fresh session. Recognized expired sessions require a new login in HA.
An unreachable camera must come back online before playback can recover.
Prolonged camera/WAN outages remain outside the established compatibility scope.

## Reporting safely

Use [the bug form](https://github.com/eduardobittencourt/tuya-camera-ha/issues/new?template=bug_report.yml).
Describe expected/actual behavior and repeatable steps. Share only reviewed,
sanitized HA error excerpts. Do not attach `.storage`, a backup, account configuration,
raw MQTT/WebRTC/SDK output, credentials, keys, IDs or a private camera image.
Security problems belong in [private reporting](../../SECURITY.md).
