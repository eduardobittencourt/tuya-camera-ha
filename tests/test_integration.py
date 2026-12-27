import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.ffmpeg import FFmpegManager
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, mock_restore_cache_with_extra_data

from custom_components.tuya_camera import (
    _cleanup_stale_devices,
    async_migrate_entry,
    async_remove_config_entry_device,
)
from custom_components.tuya_camera.config_flow import entry_data
from custom_components.tuya_camera.const import DOMAIN

from .test_config_flow import LOGIN
from .test_lan import BATTERY_CAMERA, KEY, SCHEMA


async def test_setup_creates_native_cameras_and_unload_stops_every_process(hass, tmp_path, socket_enabled):
    data = entry_data(LOGIN)
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=data)
    entry.add_to_hass(hass)
    bridge = AsyncMock()
    bridge.ready = True
    bridge.auth_required = False
    bridge.camera_status = {}
    bridge.sources = {item["camera_id"]: {"hevc": False} for item in data["cameras"]}
    bridge.source_url.side_effect = lambda cid: f"rtsp://127.0.0.1:1234/{cid}"
    with patch.object(FFmpegManager, "async_get_version", return_value=("7.0.2", 7)), \
         patch("custom_components.tuya_camera.MediaRuntime", return_value=bridge):
        assert await async_setup_component(hass, "ffmpeg", {})
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        cameras = hass.states.async_all("camera")
        assert len(cameras) == 2
        assert all(camera.state == "idle" for camera in cameras)
        assert all(camera.attributes["connection_status"] == "standby" for camera in cameras)
        relays = list(entry.runtime_data.relays.values())
        assert all(relay.url.startswith("http://127.0.0.1:") for relay in relays)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    bridge.stop.assert_awaited_once()
    assert all(relay._server is None for relay in relays)
    assert all(camera.state == "unavailable" for camera in hass.states.async_all("camera"))


async def test_migration_removes_legacy_file_and_preserves_camera_identity(hass):
    data = entry_data(LOGIN)
    camera = data.pop("cameras")[0]
    data.update(camera)
    entry = MockConfigEntry(domain=DOMAIN, version=1, unique_id="account", data=data,
                            options={"bridge_host": "old-addon", "bridge_port": 38554})
    entry.add_to_hass(hass)
    with patch.object(Path, "unlink") as unlink:
        assert await async_migrate_entry(hass, entry)
    assert entry.version == 2
    assert entry.data["cameras"] == [camera]
    assert entry.options == {}
    assert "camera_id" not in entry.data
    unlink.assert_called_once_with(True)


@pytest.mark.parametrize("battery", [False, True])
async def test_lan_entities_follow_schema_and_ha_services_use_only_local_commands(
    hass, tmp_path, socket_enabled, battery, entity_registry,
):
    data = entry_data(LOGIN)
    data["cameras"][0]["local"] = BATTERY_CAMERA["local"] if battery else {"local_key": KEY, "schema": SCHEMA}
    data["cameras"][0]["local"] = {
        **data["cameras"][0]["local"],
        "schema": [*data["cameras"][0]["local"]["schema"],
                   {"id": 999, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
                   {"id": 998, "code": "basic_flip", "mode": "rw", "property": {"type": "bool"}},
                   {"id": 146, "code": "wireless_powermode", "mode": "ro",
                    "property": {"type": "enum", "range": ["0", "1"]}},
                   {"id": 110, "code": "sd_status", "mode": "ro",
                    "property": {"type": "enum", "range": ["0", "1", "2"]}},
                   {"id": 111, "code": "sd_format_state", "mode": "ro",
                    "property": {"type": "value", "min": 0, "max": 1000, "scale": 1}}],
    }
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="account", data=data)
    entry.add_to_hass(hass)
    camera_id = data["cameras"][0]["camera_id"]
    legacy = entity_registry.async_get_or_create(
        "switch", DOMAIN, f"{camera_id}_basic_indicator", config_entry=entry,
        suggested_object_id="custom_camera_indicator",
    )
    user_disabled = entity_registry.async_get_or_create(
        "switch", DOMAIN, f"{camera_id}_basic_flip", config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    motion = entity_registry.async_get_or_create(
        "binary_sensor", DOMAIN, f"{camera_id}_movement_detect_pic", config_entry=entry,
    )
    bridge = AsyncMock()
    bridge.ready, bridge.auth_required, bridge.camera_status = True, False, {}
    bridge.sources = {item["camera_id"]: {"hevc": False} for item in data["cameras"]}
    bridge.source_url.side_effect = lambda cid: f"rtsp://127.0.0.1:1234/{cid}"
    values = {"240": False, "108": "0", "241": 7, "146": "1", "110": "0", "111": 125}
    if battery:
        values["145"] = 80
    device = MagicMock()
    device.set_value.side_effect = lambda key, value, nowait=False: values.update({key: value}) or (
        None if nowait else {"dps": values.copy()})
    device.receive.side_effect = lambda: {"dps": values.copy()}
    device.generate_payload.side_effect = lambda command, data, **kwargs: data
    device.send.side_effect = values.update
    device.status.side_effect = lambda: {"dps": values.copy()}

    simulate_idle = False

    async def start(local):
        if local.schema and not simulate_idle:
            local.connected, local.status = True, "connected"
            local._ready.set()
            local._device = device
            local._apply({"dps": values})

    async def control_session(relay, ready):
        ready()
        await asyncio.Event().wait()

    with patch.object(FFmpegManager, "async_get_version", return_value=("7.0.2", 7)), \
         patch("custom_components.tuya_camera.MediaRuntime", return_value=bridge), \
         patch("custom_components.tuya_camera.lan.LocalCamera.start", start), \
         patch("custom_components.tuya_camera.transcoder.FfmpegRelay.control_session", control_session), \
         patch("custom_components.tuya_camera.api.TuyaCameraApi.async_prepare_local_controls") as cloud:
        assert await async_setup_component(hass, "ffmpeg", {})
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        cloud.assert_not_called()
        sensors = hass.states.async_all("sensor")
        assert len(sensors) == (4 if battery else 3)
        assert {sensor.state for sensor in sensors} == ({"80.0", "1", "0", "12.5"} if battery else {"1", "0", "12.5"})
        switch = hass.states.async_all("switch")[0]
        select = hass.states.async_all("select")[0]
        number = hass.states.async_all("number")[0]
        assert len(hass.states.async_all("switch")) == 1  # No invented privacy control.
        assert entity_registry.async_get(legacy.entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert entity_registry.async_get(motion.entity_id).disabled_by is (
            er.RegistryEntryDisabler.INTEGRATION if battery else None
        )
        assert switch.state == "off"
        assert select.state == "auto"
        assert number.state == "7.0"
        assert select.attributes["options"] == ["auto", "off", "on"]
        await hass.services.async_call("switch", "turn_on", {"entity_id": switch.entity_id}, blocking=True)
        await hass.services.async_call("select", "select_option",
                                      {"entity_id": select.entity_id, "option": "on"}, blocking=True)
        await hass.services.async_call("number", "set_value",
                                      {"entity_id": number.entity_id, "value": 8}, blocking=True)
        await hass.async_block_till_done()
        if battery:
            assert [call.args[0] for call in device.send.call_args_list] == [
                {"240": True}, {"108": "2"}, {"241": 8},
            ]
            assert all(call.kwargs == {"uid": data["uid"]}
                       for call in device.generate_payload.call_args_list)
        else:
            assert device.set_value.call_args_list[0].args == ("240", True)
            assert device.set_value.call_args_list[1].args == ("108", "2")
            assert device.set_value.call_args_list[2].args == ("241", 8)
        assert hass.states.get(switch.entity_id).state == "on"
        assert hass.states.get(select.entity_id).state == "on"
        assert hass.states.get(number.entity_id).state == "8.0"
        local = entry.runtime_data.local_cameras[camera_id]
        local._apply({"dps": {"999": "invalid boolean", "998": True}})
        await hass.async_block_till_done()
        assert hass.states.get(legacy.entity_id) is None
        assert entity_registry.async_get(user_disabled.entity_id).disabled_by is er.RegistryEntryDisabler.USER
        local._apply({"dps": {"999": False}})
        await hass.async_block_till_done()
        assert hass.states.get(legacy.entity_id).state == "off"
        assert entity_registry.async_get(legacy.entity_id).disabled_by is None
        assert len(hass.states.async_all("switch")) == 2
        if battery:
            local = next(iter(entry.runtime_data.local_cameras.values()))
            last_observed = local.observed_at["wireless_electricity"]
            local.status = "standby"
            await local._close()
            await hass.async_block_till_done()
            sensor = next(sensor for sensor in sensors if sensor.attributes.get("device_class") == "battery")
            sensor = hass.states.get(sensor.entity_id)
            assert float(sensor.state) == 80
            assert sensor.attributes["last_observed"] == last_observed
            assert sensor.attributes["connection_active"] is False
            connectivity = next(state for state in hass.states.async_all("binary_sensor")
                                if state.attributes.get("device_class") == "connectivity")
            assert connectivity.state == "off"
            assert hass.states.get(select.entity_id).state == "on"
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        device.close.assert_called_once()
        if battery:
            simulate_idle = True
            mock_restore_cache_with_extra_data(hass, [
                (State(sensor.entity_id, "80", {"last_observed": last_observed}),
                 {"native_value": 80, "native_unit_of_measurement": "%"}),
                *[(State(entity.entity_id, value, {"last_observed": last_observed}), None)
                  for entity, value in ((switch, "on"), (select, "on"), (number, "8.0"))],
            ])
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            restored = hass.states.get(sensor.entity_id)
            assert float(restored.state) == 80
            assert restored.attributes["last_observed"] == last_observed
            assert restored.attributes["connection_active"] is False
            assert hass.states.get(switch.entity_id).state == "on"
            assert hass.states.get(select.entity_id).state == "on"
            assert hass.states.get(number.entity_id).state == "8.0"
            assert entity_registry.async_get(user_disabled.entity_id).disabled_by is er.RegistryEntryDisabler.USER
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


async def test_environment_cry_lullaby_and_ptz_entities_are_schema_driven(hass, socket_enabled):
    data = entry_data(LOGIN)
    data["cameras"] = [data["cameras"][0]]
    data["cameras"][0]["local"] = {
        "local_key": KEY,
        "schema": [
            {"id": 116, "code": "ptz_stop", "mode": "rw", "property": {"type": "bool"}},
            {"id": 119, "code": "ptz_control", "mode": "rw",
             "property": {"type": "enum", "range": ["0", "2", "4", "6"]}},
            {"id": 142, "code": "sensor_temperature", "mode": "ro",
             "property": {"type": "value", "min": -30, "max": 50, "scale": 0, "step": 1, "unit": "℃"}},
            {"id": 143, "code": "sensor_humidity", "mode": "ro",
             "property": {"type": "value", "min": 0, "max": 100, "scale": 0, "step": 1}},
            {"id": 167, "code": "cry_detection_switch", "mode": "rw", "property": {"type": "bool"}},
            {"id": 232, "code": "ipc_lullaby_mode", "mode": "rw",
             "property": {"type": "enum", "range": ["0", "1", "2"]}},
            {"id": 234, "code": "ipc_lullaby_control", "mode": "rw",
             "property": {"type": "enum", "range": ["0", "1", "2", "3"]}},
            {"id": 235, "code": "ipc_lullaby_list", "mode": "rw",
             "property": {"type": "enum", "range": ["0", "1", "2"]}},
            {"id": 237, "code": "baby_cry_upload", "mode": "ro", "property": {"type": "string", "maxlen": 255}},
            {"id": 239, "code": "temp_min_switch", "mode": "rw", "property": {"type": "bool"}},
            {"id": 240, "code": "temp_max_cvalue", "mode": "rw",
             "property": {"type": "value", "min": 0, "max": 50, "scale": 0, "step": 1, "unit": "℃"}},
            {"id": 241, "code": "temp_min_cvalue", "mode": "rw",
             "property": {"type": "value", "min": 0, "max": 50, "scale": 0, "step": 1, "unit": "℃"}},
            {"id": 243, "code": "temp_max_switch", "mode": "rw", "property": {"type": "bool"}},
            {"id": 251, "code": "crying_trans_phase", "mode": "rw",
             "property": {"type": "enum", "range": ["1", "2", "3"]}},
        ],
    }
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="account_env", data=data)
    entry.add_to_hass(hass)
    camera_id = data["cameras"][0]["camera_id"]
    bridge = AsyncMock()
    bridge.ready, bridge.auth_required, bridge.camera_status = True, False, {}
    bridge.sources = {camera_id: {"hevc": False}}
    bridge.source_url.side_effect = lambda cid: f"rtsp://127.0.0.1:1234/{cid}"
    values = {
        "142": 22, "143": 66, "167": True, "232": "2", "234": "0", "235": "1",
        "237": "initial-cry-token", "239": False, "240": 30, "241": 18, "243": True, "251": "3",
    }
    device = MagicMock()
    # Stateless PTZ commands return {} without echoing back in status().
    device.set_value.side_effect = lambda key, value, nowait=False: (
        {} if key in ("116", "119") else (values.update({key: value}) or {"dps": values.copy()})
    )
    device.status.side_effect = lambda: {"dps": values.copy()}

    async def start(local):
        local.connected, local.status = True, "connected"
        local._ready.set()
        local._device = device
        local._apply({"dps": values})

    with patch.object(FFmpegManager, "async_get_version", return_value=("7.0.2", 7)), \
         patch("custom_components.tuya_camera.MediaRuntime", return_value=bridge), \
         patch("custom_components.tuya_camera.lan.LocalCamera.start", start):
        assert await async_setup_component(hass, "ffmpeg", {})
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        temp = next(s for s in hass.states.async_all("sensor") if s.attributes.get("device_class") == "temperature")
        hum = next(s for s in hass.states.async_all("sensor") if s.attributes.get("device_class") == "humidity")
        assert float(temp.state) == 22.0
        assert temp.attributes["unit_of_measurement"] == "°C"
        assert float(hum.state) == 66.0
        assert hum.attributes["unit_of_measurement"] == "%"

        numbers = hass.states.async_all("number")
        assert len(numbers) == 2
        assert all(n.attributes["unit_of_measurement"] == "°C" for n in numbers)
        assert len(hass.states.async_all("switch")) == 3
        assert len(hass.states.async_all("select")) == 3

        cry = next(s for s in hass.states.async_all("binary_sensor") if s.attributes.get("device_class") == "sound")
        assert cry.state == "off"  # Cached snapshot must not trigger cry detection.
        local = entry.runtime_data.local_cameras[camera_id]
        local._apply({"dps": {"237": "fresh-cry-event"}}, live=True)
        await hass.async_block_till_done()
        assert hass.states.get(cry.entity_id).state == "on"
        assert "fresh-cry-event" not in str(local.__dict__)

        buttons = sorted(hass.states.async_all("button"), key=lambda s: s.entity_id)
        assert len(buttons) == 5
        ptz_up = next(b for b in buttons if b.entity_id.endswith("_ptz_up"))
        ptz_stop = next(b for b in buttons if b.entity_id.endswith("_ptz_stop"))
        await hass.services.async_call("button", "press", {"entity_id": ptz_up.entity_id}, blocking=True)
        await hass.services.async_call("button", "press", {"entity_id": ptz_stop.entity_id}, blocking=True)
        await hass.async_block_till_done()
        assert device.set_value.call_args_list[-2].args == ("119", "0")
        assert device.set_value.call_args_list[-1].args == ("116", True)
        assert local.connected  # Stateless PTZ must not disconnect the LAN socket.
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_fahrenheit_restart_restores_temperature_sensor_and_thresholds_in_native_celsius(hass, socket_enabled):
    from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

    hass.config.units = US_CUSTOMARY_SYSTEM
    data = entry_data(LOGIN)
    data["cameras"] = [data["cameras"][0]]
    data["cameras"][0]["local"] = {
        "local_key": KEY,
        "schema": [
            {"id": 145, "code": "wireless_electricity", "mode": "ro",
             "property": {"type": "value", "min": 0, "max": 100, "scale": 0, "step": 1, "unit": "%"}},
            {"id": 142, "code": "sensor_temperature", "mode": "ro",
             "property": {"type": "value", "min": -300, "max": 500, "scale": 1, "step": 1, "unit": "℃"}},
            {"id": 240, "code": "temp_max_cvalue", "mode": "rw",
             "property": {"type": "value", "min": 0, "max": 50, "scale": 0, "step": 1, "unit": "℃"}},
            {"id": 241, "code": "temp_min_cvalue", "mode": "rw",
             "property": {"type": "value", "min": 0, "max": 50, "scale": 0, "step": 1, "unit": "℃"}},
        ],
    }
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="account_f", data=data)
    entry.add_to_hass(hass)
    camera_id = data["cameras"][0]["camera_id"]
    bridge = AsyncMock()
    bridge.ready, bridge.auth_required, bridge.camera_status = True, False, {}
    bridge.sources = {camera_id: {"hevc": False}}
    bridge.source_url.side_effect = lambda cid: f"rtsp://127.0.0.1:1234/{cid}"
    simulate_idle = False
    values = {"145": 80, "142": 200, "240": 30, "241": 0}
    device = MagicMock()
    device.generate_payload.side_effect = lambda _cmd, dps, uid="": dps
    device.send.side_effect = lambda dps: (values.update(dps) or {"dps": values.copy()})
    device.receive.side_effect = lambda: None

    async def start(local):
        if simulate_idle:
            local.status = "standby"
            return
        local.connected, local.status = True, "connected"
        local._ready.set()
        local._device = device
        local.wake_media = None
        local._control_initialized = True
        local._apply({"dps": values.copy()})

    with patch.object(FFmpegManager, "async_get_version", return_value=("7.0.2", 7)), \
         patch("custom_components.tuya_camera.MediaRuntime", return_value=bridge), \
         patch("custom_components.tuya_camera.lan.LocalCamera.start", start):
        assert await async_setup_component(hass, "ffmpeg", {})
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        temp = next(s for s in hass.states.async_all("sensor") if s.attributes.get("device_class") == "temperature")
        numbers = {s.entity_id: s for s in hass.states.async_all("number")}
        low = next(s for eid, s in numbers.items() if "low_temperature" in eid)
        high = next(s for eid, s in numbers.items() if "high_temperature" in eid)
        assert float(temp.state) == pytest.approx(68.0)
        assert temp.attributes["unit_of_measurement"] == "°F"
        assert float(low.state) == pytest.approx(32.0)
        assert low.attributes["unit_of_measurement"] == "°F"
        assert float(high.state) == pytest.approx(86.0)
        assert high.attributes["unit_of_measurement"] == "°F"

        # Writing 87 °F (~30.56 °C) must snap to the 1 °C schema grid (31 °C) instead of failing.
        await hass.services.async_call("number", "set_value", {"entity_id": high.entity_id, "value": 87}, blocking=True)
        await hass.async_block_till_done()
        assert values["240"] == 31
        assert entry.runtime_data.local_cameras[camera_id].values["temp_max_cvalue"] == 31
        values["240"] = 30
        entry.runtime_data.local_cameras[camera_id].values["temp_max_cvalue"] = 30

        last_observed = entry.runtime_data.local_cameras[camera_id].observed_at["sensor_temperature"]
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        simulate_idle = True
        # Exercise both display-unit fallback (extra_data=None) and RestoreNumber extra_data.
        mock_restore_cache_with_extra_data(hass, [
            (State(temp.entity_id, "68.0", {"unit_of_measurement": "°F", "last_observed": last_observed}), None),
            (State(low.entity_id, "32.0", {"unit_of_measurement": "°F", "last_observed": last_observed}), None),
            (State(high.entity_id, "86.0", {"unit_of_measurement": "°F", "last_observed": last_observed}),
             {"native_max_value": 50.0, "native_min_value": 0.0, "native_step": 1.0,
              "native_unit_of_measurement": "°C", "native_value": 30.0}),
        ])
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        local = entry.runtime_data.local_cameras[camera_id]
        assert local.values["sensor_temperature"] == 200
        assert local.values["temp_min_cvalue"] == 0
        assert local.values["temp_max_cvalue"] == 30
        assert float(hass.states.get(temp.entity_id).state) == pytest.approx(68.0)
        assert float(hass.states.get(low.entity_id).state) == pytest.approx(32.0)
        assert float(hass.states.get(high.entity_id).state) == pytest.approx(86.0)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_battery_camera_send_action_skips_waiting_for_write_only_ptz_observation(hass):
    from custom_components.tuya_camera.lan import LocalCamera

    camera = {
        "camera_id": "bat_ptz",
        "camera_name": "Battery PTZ",
        "local": {
            "local_key": KEY,
            "schema": [
                {"id": 145, "code": "wireless_electricity", "mode": "ro",
                 "property": {"type": "value", "min": 0, "max": 100, "scale": 0, "step": 1}},
                {"id": 101, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
                {"id": 116, "code": "ptz_stop", "mode": "wo", "property": {"type": "bool"}},
            ],
        },
    }
    local = LocalCamera(hass, "entry_bat", camera, account_uid="uid")
    device = MagicMock()
    device.generate_payload.side_effect = lambda _cmd, dps, uid="": dps
    device.send.side_effect = lambda dps: {"dps": dps}
    device.receive.side_effect = [None, {"dps": {"101": False}}, None]
    local._device = device
    local.connected = True
    local._control_initialized = False
    local._startup_drained = False
    local._ready.set()

    await local.send_action("ptz_stop", True)

    assert device.send.call_args_list[0].args == ({"116": True},)
    assert local.connected
    assert local._startup_drained is True
    # Stateless PTZ must not bypass the first stateful command's observation gate.
    assert local._control_initialized is False

    await local.write("basic_indicator", True)
    assert local._control_initialized is True
    assert local.values["basic_indicator"] is True


async def test_cry_pulse_expires_independently_of_lan_lock(hass, monkeypatch):
    import asyncio
    import time

    from custom_components.tuya_camera.lan import LocalCamera

    camera = {
        "camera_id": "cry_cam",
        "camera_name": "Baby",
        "local": {
            "local_key": KEY,
            "schema": [
                {"id": 237, "code": "baby_cry_upload", "mode": "ro", "property": {"type": "string"}},
            ],
        },
    }
    local = LocalCamera(hass, "entry_cry", camera)
    loop = asyncio.get_running_loop()
    real_call_later = loop.call_later
    monkeypatch.setattr(loop, "call_later", lambda delay, cb, *args: real_call_later(0.02 if delay == 10 else delay, cb, *args))

    local._apply({"dps": {"237": "fresh-cry"}}, live=True)
    assert local.cry is True
    local._cry_until = time.monotonic() - 1
    async with local._lock:
        await asyncio.sleep(0.05)
        assert local.cry is False
    await local._close()


async def test_delayed_initial_report_during_write_confirmation_does_not_pulse_cry(hass):
    from custom_components.tuya_camera.lan import LocalCamera

    camera = {
        "camera_id": "write_cry",
        "camera_name": "Baby",
        "local": {
            "local_key": KEY,
            "schema": [
                {"id": 101, "code": "basic_indicator", "mode": "rw", "property": {"type": "bool"}},
                {"id": 237, "code": "baby_cry_upload", "mode": "ro", "property": {"type": "string"}},
            ],
        },
    }
    local = LocalCamera(hass, "entry_wc", camera)
    device = MagicMock()
    device.set_value.return_value = {}
    device.receive.side_effect = [{"dps": {"101": True, "237": "cached-cry"}, "initial": True}]
    local._device = device
    local.media_client = object()
    local.connected = True
    local._ready.set()

    await local.write("basic_indicator", True)

    assert local.values["basic_indicator"] is True
    assert local.cry is False
    await local._close()


@pytest.mark.parametrize(("maximum", "scale", "raw", "expected"), [
    (100, 1, 100, 100), (100, 1, 10, 10), (100, 1, 0, 0),
    (100, 0, 80, 80), (1000, 1, 825, 82.5),
])
def test_battery_percentage_and_restore(maximum, scale, raw, expected):
    from custom_components.tuya_camera.sensor import CameraSensor

    code = "wireless_electricity"
    entry = MagicMock()
    local = entry.runtime_data.local_cameras["cam"]
    local.schema = {code: {"property": {"type": "value", "min": 0, "max": maximum, "scale": scale}}}
    local.values = {}
    local.observed_at = {}
    sensor = CameraSensor(entry, {"camera_id": "cam", "camera_name": "Camera"}, code, "Battery")
    old = State("sensor.battery", str(raw / 10 ** scale), {"last_observed": "2026-01-01T00:00:00+00:00"})
    sensor.restore_observation(old)
    assert sensor.native_value == expected
    saved = State("sensor.battery", str(sensor.native_value), sensor.extra_state_attributes)
    local.values.clear()
    sensor.restore_observation(saved)
    assert local.values[code] == raw
    assert sensor.native_value == expected


async def test_setup_prunes_stale_devices_after_camera_repair_and_supports_manual_removal(
    hass, socket_enabled, device_registry, entity_registry,
):
    data = entry_data(LOGIN)
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=data)
    entry.add_to_hass(hass)

    def make_bridge(cameras):
        bridge = AsyncMock()
        bridge.ready = True
        bridge.auth_required = False
        bridge.camera_status = {}
        bridge.sources = {item["camera_id"]: {"hevc": False} for item in cameras}
        bridge.source_url.side_effect = lambda cid: f"rtsp://127.0.0.1:1234/{cid}"
        return bridge

    bridge_v1 = make_bridge(data["cameras"])
    with patch.object(FFmpegManager, "async_get_version", return_value=("7.0.2", 7)), \
         patch("custom_components.tuya_camera.MediaRuntime", return_value=bridge_v1):
        assert await async_setup_component(hass, "ffmpeg", {})
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.supports_remove_device is True
        old_kitchen = device_registry.async_get_device_by_identifier((DOMAIN, "one"), entry.entry_id)
        doorbell = device_registry.async_get_device_by_identifier((DOMAIN, "two"), entry.entry_id)
        assert old_kitchen is not None
        assert doorbell is not None
        stale_disabled = entity_registry.async_get_or_create(
            "binary_sensor", DOMAIN, "one_movement_detect_pic", config_entry=entry, device_id=old_kitchen.id,
            disabled_by=er.RegistryEntryDisabler.INTEGRATION,
        )
        device_registry.async_update_device(doorbell.id, name_by_user="Front Door")
        # Active devices must not be manually deleted while still configured.
        assert await async_remove_config_entry_device(hass, entry, old_kitchen) is False
        assert await async_remove_config_entry_device(hass, entry, doorbell) is False

        # Re-pairing replaces camera "one" with "one_repaired" under the same name.
        updated_data = {
            **entry.data,
            "cameras": [
                {**entry.data["cameras"][0], "camera_id": "one_repaired"},
                entry.data["cameras"][1],
            ],
        }
        hass.config_entries.async_update_entry(entry, data=updated_data)
        # Even before reload, a device absent from entry.data is removable.
        assert await async_remove_config_entry_device(hass, entry, old_kitchen) is True
        assert await async_remove_config_entry_device(hass, entry, doorbell) is False

        bridge_v2 = make_bridge(updated_data["cameras"])
        with patch("custom_components.tuya_camera.MediaRuntime", return_value=bridge_v2):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()

        assert device_registry.async_get_device_by_identifier((DOMAIN, "one"), entry.entry_id) is None
        assert entity_registry.async_get_entity_id("camera", DOMAIN, "one_camera") is None
        assert entity_registry.async_get(stale_disabled.entity_id) is None
        new_kitchen = device_registry.async_get_device_by_identifier((DOMAIN, "one_repaired"), entry.entry_id)
        assert new_kitchen is not None
        kept_doorbell = device_registry.async_get_device_by_identifier((DOMAIN, "two"), entry.entry_id)
        assert kept_doorbell is not None
        assert kept_doorbell.name_by_user == "Front Door"
        assert entity_registry.async_get_entity_id("camera", DOMAIN, "one_repaired_camera") == "camera.kitchen"
        assert len(dr.async_entries_for_config_entry(device_registry, entry.entry_id)) == 2
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_remove_config_entry_device_handles_unloaded_entry_and_empty_cameras(hass, device_registry):
    data = entry_data(LOGIN)
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=data)
    entry.add_to_hass(hass)
    stale = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "removed_camera")},
        name="Old Kitchen",
    )
    active = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "one")},
        name="Kitchen",
    )
    unidentified = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("other_domain", "foreign")},
        name="Unrelated",
    )
    assert await async_remove_config_entry_device(hass, entry, stale) is True
    assert await async_remove_config_entry_device(hass, entry, active) is False
    assert await async_remove_config_entry_device(hass, entry, unidentified) is True

    # Empty camera list must not wipe devices during automatic cleanup.
    empty_entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_empty", data={"cameras": []})
    empty_entry.add_to_hass(hass)
    preserved = device_registry.async_get_or_create(
        config_entry_id=empty_entry.entry_id,
        identifiers={(DOMAIN, "still_here")},
        name="Preserved",
    )
    _cleanup_stale_devices(hass, empty_entry)
    assert device_registry.async_get(preserved.id) is not None


async def test_reconfigure_with_failed_probe_does_not_prune_existing_camera_device(
    hass, socket_enabled, device_registry,
):
    from dataclasses import replace

    from .test_config_flow import INPUT

    data = entry_data(LOGIN)
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=data)
    entry.add_to_hass(hass)

    def make_bridge(cameras):
        bridge = AsyncMock()
        bridge.ready = True
        bridge.auth_required = False
        bridge.camera_status = {}
        bridge.sources = {item["camera_id"]: {"hevc": False} for item in cameras}
        bridge.source_url.side_effect = lambda cid: f"rtsp://127.0.0.1:1234/{cid}"
        return bridge

    partial_login = replace(
        LOGIN,
        cameras=(LOGIN.cameras[0],),
        indeterminate_device_ids=frozenset({"two"}),
    )
    with patch.object(FFmpegManager, "async_get_version", return_value=("7.0.2", 7)), \
         patch("custom_components.tuya_camera.MediaRuntime", side_effect=lambda _s, d, *_a: make_bridge(d["cameras"])):
        assert await async_setup_component(hass, "ffmpeg", {})
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        doorbell = device_registry.async_get_device_by_identifier((DOMAIN, "two"), entry.entry_id)
        assert doorbell is not None
        device_registry.async_update_device(doorbell.id, name_by_user="Front Door")

        with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_login", return_value=partial_login):
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id},
            )
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"next_step_id": "reauth_password"},
            )
            await hass.config_entries.flow.async_configure(result["flow_id"], INPUT)
            await hass.async_block_till_done()

        kept_kitchen = device_registry.async_get_device_by_identifier((DOMAIN, "one"), entry.entry_id)
        kept_doorbell = device_registry.async_get_device_by_identifier((DOMAIN, "two"), entry.entry_id)
        assert kept_kitchen is not None
        assert kept_doorbell is not None
        assert kept_doorbell.name_by_user == "Front Door"
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_pending_local_refresh_retries_across_reloads_until_it_succeeds(hass, socket_enabled):
    from .test_config_flow import LOGIN

    data = {
        **entry_data(LOGIN),
        "local_controls_initialized": True,
        "local_media_initialized": True,
        "local_refresh_pending": ["one"],
    }
    data["cameras"][0]["local"] = {"local_key": "a" * 16, "mac": "aa:bb", "media_password": "saved", "schema": []}
    data["cameras"][1]["local"] = {"local_key": "b" * 16, "mac": "cc:dd", "media_password": "saved", "schema": []}
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=data)
    entry.add_to_hass(hass)

    def make_bridge(cameras):
        bridge = AsyncMock()
        bridge.ready = True
        bridge.auth_required = False
        bridge.camera_status = {}
        bridge.sources = {item["camera_id"]: {"hevc": False} for item in cameras}
        bridge.source_url.side_effect = lambda cid: f"rtsp://127.0.0.1:1234/{cid}"
        return bridge

    rotated = {"local_key": "c" * 16, "mac": "aa:bb", "schema": []}
    media_attempts = 0

    async def fake_prepare_media(entry_payload):
        nonlocal media_attempts
        media_attempts += 1
        # Fail first media fetch (leave camera "one" without media_password), succeed on next reload.
        if media_attempts == 1:
            return entry_payload["cameras"]
        return [
            {**cam, "local": {**cam["local"], "media_password": "test-media-password"}}
            if cam.get("local") and not cam["local"].get("media_password")
            else cam
            for cam in entry_payload["cameras"]
        ]

    with patch.object(FFmpegManager, "async_get_version", return_value=("7.0.2", 7)), \
         patch("custom_components.tuya_camera.MediaRuntime", side_effect=lambda _s, d, *_a: make_bridge(d["cameras"])), \
         patch("custom_components.tuya_camera.discover", return_value=None), \
         patch("custom_components.tuya_camera.lan.LocalCamera.start", AsyncMock()), \
         patch("custom_components.tuya_camera.api.TuyaCameraApi.async_local_config",
               AsyncMock(side_effect=[None, rotated])) as fetch_local, \
         patch("custom_components.tuya_camera.api.TuyaCameraApi.async_prepare_local_media",
               side_effect=fake_prepare_media):
        assert await async_setup_component(hass, "ffmpeg", {})

        # First setup: control refresh fails transiently; keep saved local config and pending list.
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.data["cameras"][0]["local"]["local_key"] == "a" * 16
        assert entry.data["cameras"][1]["local"]["local_key"] == "b" * 16
        assert entry.data["local_controls_initialized"] is True
        assert entry.data["local_refresh_pending"] == ["one"]
        assert fetch_local.await_count == 1

        # Second setup (reload): control refresh succeeds with rotated key, but media fetch fails transiently.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.data["cameras"][0]["local"]["local_key"] == "c" * 16
        assert "media_password" not in entry.data["cameras"][0]["local"]
        assert "local_refresh_pending" not in entry.data
        assert entry.data["local_media_initialized"] is False
        assert fetch_local.await_count == 2
        assert media_attempts == 1

        # Third setup (reload): media fetch retries and completes.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.data["cameras"][0]["local"]["media_password"] == "test-media-password"
        assert entry.data["local_media_initialized"] is True
        assert fetch_local.await_count == 2
        assert media_attempts == 2

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
