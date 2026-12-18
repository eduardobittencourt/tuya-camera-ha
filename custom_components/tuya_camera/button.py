"""Schema-driven stateless LAN camera action buttons (such as PTZ)."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity

from .const import CONF_CAMERAS
from .entity import PTZ_DIRECTIONS, LocalEntity, supported


async def async_setup_entry(hass, entry, async_add_entities):
    entities = []
    for camera in entry.data[CONF_CAMERAS]:
        local = entry.runtime_data.local_cameras[camera["camera_id"]]
        if supported(local, "ptz_control", "enum", writable=True):
            allowed = set(local.schema["ptz_control"].get("property", {}).get("range", []))
            for raw_value, key, name in PTZ_DIRECTIONS:
                if raw_value in allowed:
                    entities.append(CameraActionButton(entry, camera, "ptz_control", raw_value, key, name))
        if supported(local, "ptz_stop", "bool", writable=True):
            entities.append(CameraActionButton(entry, camera, "ptz_stop", True, "ptz_stop", "PTZ stop"))
    if entities:
        async_add_entities(entities)


class CameraActionButton(LocalEntity, ButtonEntity):
    """Trigger a validated stateless LAN DP command."""

    def __init__(self, entry, camera: dict, code: str, value, key: str, name: str) -> None:
        super().__init__(entry, camera, code, name)
        self._value = value
        self._attr_unique_id = f"{camera['camera_id']}_{key}"
        self._attr_translation_key = key

    @property
    def available(self) -> bool:
        return self.local.connected or self.local.on_demand

    @property
    def extra_state_attributes(self) -> dict:
        return {"transport": "lan", "connection_active": self.local.connected}

    async def async_press(self) -> None:
        await self.local.send_action(self.code, self._value)
