"""Diagnostics that never include account identifiers, sessions or stream URLs."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from . import VERSION

SESSION_FACTS = ("since", "until", "ended", "camera_closed")


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict:
    runtime = entry.runtime_data
    media_stats = []
    for camera_id in runtime.relays:
        if runtime.media.sources.get(camera_id, {}).get("transport") == "lan":
            try:
                response = await runtime.media.local_request(camera_id, "stats")
                media_stats.append(response.get("dps", {}))
            except Exception:  # noqa: BLE001 - never expose IPC/dependency details
                media_stats.append({"active": False})
    sessions = [
        {key: value for key, value in trace.items()
         if key in SESSION_FACTS}
        | {"video": stats["Video"], "audio": stats["Audio"]}
        for history in runtime.media.lan_history.values() for trace, stats in history
    ]
    return {
        "lan_sessions": sessions,
        "local_media_stats": media_stats,
        "integration_version": VERSION,
        "media_implementation": "python",
        "media_ready": runtime.media.ready,
        "reauth_required": runtime.media.auth_required,
        "local_controls": [{"status": local.status, "connected": local.connected,
                            "supported_functions": sorted(local.schema), "on_demand": local.on_demand,
                            "last_observed": dict(local.observed_at)}
                           for local in runtime.local_cameras.values()],
        "cameras": [
            {"media_transport": runtime.media.sources.get(camera_id, {}).get("transport", "cloud"),
             "media_activity": dict(runtime.media.camera_status.get(camera_id, {}).get("activity", {})),
             "cloud_wakes": runtime.media.camera_status.get(camera_id, {}).get("cloud_wakes", 0),
             "connection_status": runtime.media.camera_status.get(camera_id, {}).get("state", "standby"),
             "active_media_processes": relay.active_processes}
            for camera_id, relay in runtime.relays.items()
        ],
    }
