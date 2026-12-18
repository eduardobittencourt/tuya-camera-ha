"""Numeric camera controls with schema-derived limits, scale and step."""
from homeassistant.components.number import NumberDeviceClass, NumberMode, RestoreNumber
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory

from .const import CONF_CAMERAS
from .entity import (
    NUMBERS,
    LocalEntity,
    async_setup_confirmed_entities,
    restored_temperature_value,
    supported,
)


async def async_setup_entry(hass, entry, async_add_entities):
    await async_setup_confirmed_entities(hass, entry, async_add_entities, "number", [
        CameraNumber(entry, camera, code, name)
        for camera in entry.data[CONF_CAMERAS]
        for code, name in NUMBERS.items()
        if supported(entry.runtime_data.local_cameras[camera["camera_id"]], code, "value", writable=True)
    ])


class CameraNumber(LocalEntity, RestoreNumber):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(self, entry, camera, code, name):
        super().__init__(entry, camera, code, name)
        prop = self.local.schema[code]["property"]
        self._factor = 10 ** prop.get("scale", 0)
        self._min_raw = prop["min"]
        self._max_raw = prop["max"]
        self._step_raw = prop.get("step", 1)
        self._attr_native_min_value = self._min_raw / self._factor
        self._attr_native_max_value = self._max_raw / self._factor
        self._attr_native_step = self._step_raw / self._factor
        self._attr_native_unit_of_measurement = prop.get("unit") or None
        if code in ("temp_min_cvalue", "temp_max_cvalue"):
            self._attr_device_class = NumberDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    @property
    def native_value(self) -> float | None:
        value = self.local.values.get(self.code)
        return value / self._factor if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    async def async_set_native_value(self, value: float) -> None:
        raw = value * self._factor
        if self.device_class == NumberDeviceClass.TEMPERATURE and self._step_raw > 0:
            tolerance = self._step_raw / 2 + 1e-6
            if not (self._min_raw - tolerance <= raw <= self._max_raw + tolerance):
                raise HomeAssistantError("Invalid camera value")
            clamped = min(max(raw, self._min_raw), self._max_raw)
            steps = round((clamped - self._min_raw) / self._step_raw)
            snapped = min(max(self._min_raw + steps * self._step_raw, self._min_raw), self._max_raw)
            await self.local.write(self.code, int(snapped))
            return
        if abs(raw - round(raw)) > 1e-6:
            raise HomeAssistantError("Invalid camera value")
        await self.local.write(self.code, round(raw))

    def restored_state_value(self, state, extra_data=None):
        if self.device_class == NumberDeviceClass.TEMPERATURE:
            return restored_temperature_value(state, extra_data, self.native_unit_of_measurement, self._factor)
        return self.restored_value(state.state)

    def restored_value(self, value: str):
        return float(value) * self._factor
