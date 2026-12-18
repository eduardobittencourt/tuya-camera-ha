"""Read camera telemetry from the local DP connection."""
from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.helpers.entity import EntityCategory

from .const import CONF_CAMERAS
from .entity import SENSORS, LocalEntity, async_setup_confirmed_entities, restored_temperature_value


async def async_setup_entry(hass, entry, async_add_entities):
    await async_setup_confirmed_entities(hass, entry, async_add_entities, "sensor", [
        CameraSensor(entry, camera, code, name)
        for camera in entry.data[CONF_CAMERAS]
        for code, name in SENSORS.items()
        if entry.runtime_data.local_cameras[camera["camera_id"]].schema.get(code, {}).get("property", {}).get("type")
        in ("value", "enum")
    ])


class CameraSensor(LocalEntity, RestoreSensor):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry, camera, code, name):
        super().__init__(entry, camera, code, name)
        prop = self.local.schema[code]["property"]
        self._factor = 10 ** prop.get("scale", 0)
        # Some battery schemas already report whole percentages despite scale 1.
        self._whole_percent = code == "wireless_electricity" and prop.get("max") == 100 and self._factor == 10
        if self._whole_percent:
            self._factor = 1
        self._attr_native_unit_of_measurement = prop.get("unit") or None
        if code == "wireless_electricity":
            self._attr_device_class = SensorDeviceClass.BATTERY
            self._attr_native_unit_of_measurement = PERCENTAGE
        elif code == "sensor_temperature":
            self._attr_entity_category = None
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        elif code == "sensor_humidity":
            self._attr_entity_category = None
            self._attr_device_class = SensorDeviceClass.HUMIDITY
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self):
        value = self.local.values.get(self.code)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value / self._factor
        return value

    @property
    def extra_state_attributes(self):
        attributes = super().extra_state_attributes
        if self._whole_percent:
            attributes["battery_scale"] = 0
        return attributes

    def restored_state_value(self, state, extra_data=None):
        if self._whole_percent and "battery_scale" not in state.attributes:
            # Undo the previous division once when restoring a sleeping camera.
            return round(float(state.state) * 10, 6)
        if self.device_class == SensorDeviceClass.TEMPERATURE:
            return restored_temperature_value(state, extra_data, self.native_unit_of_measurement, self._factor)
        return self.restored_value(state.state)

    def restored_value(self, value: str):
        if self.local.schema[self.code]["property"]["type"] == "enum":
            return value
        return float(value) * self._factor
