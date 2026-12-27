import asyncio
import json
from unittest.mock import AsyncMock

from custom_components.tuya_camera.api import CameraInfo, TuyaCameraApi


class FakeClient:
    async def _call(self, action, payload, version=None):
        if action == "m.life.home.space.list":
            return {"result": [{"gid": 123}]}
        if action == "m.life.my.group.device.list":
            assert payload == {"gid": "123"}
            assert version == "2.2"
            return {
                "result": [
                    {
                        "deviceId": "camera-1",
                        "deviceName": "Kitchen",
                        "productId": "camera-product",
                    },
                    {
                        "devId": "camera-2",
                        "name": "Doorbell",
                    },
                    {
                        "deviceId": "light-1",
                        "deviceName": "Hall light",
                    },
                ]
            }
        assert action == "smartlife.m.rtc.config.get"
        if payload["devId"].startswith("camera-"):
            return {"success": True, "result": {"skill": "video"}}
        return {"success": False, "errorCode": "NOT_SUPPORTED"}


def test_discovery_returns_only_camera_categories():
    api = TuyaCameraApi(None)
    cameras = asyncio.run(api._async_discover_devices(FakeClient()))
    assert [(camera.device_id, camera.name) for camera in cameras] == [
        ("camera-2", "Doorbell"),
        ("camera-1", "Kitchen"),
    ]


async def test_discovery_records_indeterminate_devices_when_rtc_probe_fails():
    class FlakyClient(FakeClient):
        async def _call(self, action, payload, version=None):
            if action == "smartlife.m.rtc.config.get" and payload["devId"] == "camera-2":
                raise RuntimeError("transient-rtc-error")
            return await super()._call(action, payload, version=version)

    api = TuyaCameraApi(None)
    indeterminate: set[str] = set()
    cameras = await api._async_discover_devices(FlakyClient(), indeterminate=indeterminate)
    assert [(camera.device_id, camera.name) for camera in cameras] == [("camera-1", "Kitchen")]
    assert indeterminate == {"camera-2"}
    # Calling without the optional collector still skips the failed probe cleanly.
    assert [(c.device_id, c.name) for c in await api._async_discover_devices(FlakyClient())] == [
        ("camera-1", "Kitchen"),
    ]


async def test_login_propagates_indeterminate_device_ids():
    from types import SimpleNamespace
    from unittest.mock import patch

    class LoginClient(FakeClient):
        def __init__(self):
            self.login_result = {"partnerIdentity": "partner", "timezoneId": "America/Sao_Paulo"}

        async def login_with_password(self, _password, _country_code):
            return SimpleNamespace(sid="sid", ecode="ecode", uid="uid", endpoint="https://a1.tuyaus.com/api.json")

        async def _call(self, action, payload, version=None):
            if action == "smartlife.m.user.info.get":
                return {}
            if action == "smartlife.m.rtc.config.get" and payload["devId"] == "camera-2":
                raise RuntimeError("transient-rtc-error")
            return await super()._call(action, payload, version=version)

    api = TuyaCameraApi(None)
    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=LoginClient()), \
         patch.object(api, "async_local_config", AsyncMock(return_value=None)):
        result = await api.async_login("user@example.invalid", "secret", "55", "tuya_smart")
    assert [camera.device_id for camera in result.cameras] == ["camera-1"]
    assert result.indeterminate_device_ids == frozenset({"camera-2"})


async def test_lan_bootstrap_uses_exact_device_and_product_without_cloud_states():
    client = AsyncMock()
    client._call.side_effect = [
        {"result": {"devId": "camera", "localKey": "test-lan-key1234", "mac": "aa:bb",
                    "dataPointInfo": {"dps": {"108": "2"}}, "secKey": "not-for-HA"}},
        {"result": [{"id": "other", "schemaInfo": {"schema": json.dumps([
            {"id": 105, "code": "basic_private", "mode": "rw", "property": {"type": "bool"}},
        ])}}, {"id": "product", "schemaInfo": {"schema": json.dumps([
            {"id": 108, "code": "basic_nightvision", "mode": "rw", "property": {"type": "enum"}},
        ])}}]},
    ]
    result = await TuyaCameraApi(None).async_local_config(client, CameraInfo("camera", "Camera", "product"))
    assert result == {"local_key": "test-lan-key1234", "mac": "aa:bb", "schema": [
        {"id": 108, "code": "basic_nightvision", "mode": "rw", "property": {"type": "enum"}},
    ]}
    assert "dps" not in result
    assert "secKey" not in result
    assert "test-lan-key1234" not in repr(CameraInfo("camera", "Camera", local_config=result))


async def test_lan_bootstrap_failure_preserves_stream_only_setup():
    client = AsyncMock()
    client._call.side_effect = RuntimeError("private-response")
    assert await TuyaCameraApi(None).async_local_config(client, CameraInfo("camera", "Camera")) is None


async def test_media_provisioning_caches_only_device_password_and_reuses_it():
    client = AsyncMock()
    client._call.return_value = {"result": {"password": "test-media", "p2pConfig": {"secret": "discard"}}}
    data = {"application": "tuya_smart", "username": "test", "api_host": "a1.tuyaus.com", "sid": "sid",
            "ecode": "ecode", "uid": "uid", "phone_device_id": "phone",
            "cameras": [{"camera_id": "camera", "local": {"local_key": "test-lan-key1234", "schema": []}}]}
    from unittest.mock import patch

    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=client):
        cameras = await TuyaCameraApi(None).async_prepare_local_media(data)
        assert cameras[0]["local"] == {"local_key": "test-lan-key1234", "schema": [], "media_password": "test-media"}
        assert data["cameras"][0]["local"].get("media_password") is None
        data["cameras"] = cameras
        assert await TuyaCameraApi(None).async_prepare_local_media(data) == cameras
    client._call.assert_awaited_once_with("m.ipc.v4.rtc.config.get", {"devId": "camera"}, version="1.0")


async def test_media_provisioning_records_public_audio_codec_from_skill():
    client = AsyncMock()
    client._call.return_value = {
        "result": {
            "password": "test-media",
            "skill": json.dumps({"audios": [{"codecType": 105, "sampleRate": 8000, "channels": 1}]}),
        }
    }
    data = {"application": "tuya_smart", "username": "test", "api_host": "a1.tuyaus.com", "sid": "sid",
            "ecode": "ecode", "uid": "uid", "phone_device_id": "phone",
            "cameras": [{"camera_id": "camera", "local": {"local_key": "test-lan-key1234", "schema": []}}]}
    from unittest.mock import patch

    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=client):
        cameras = await TuyaCameraApi(None).async_prepare_local_media(data)
    assert cameras[0]["local"]["audio_codec"] == "PCMU/8000/1"


async def test_media_provisioning_ignores_invalid_audio_metadata():
    client = AsyncMock()
    client._call.return_value = {
        "result": {
            "password": "test-media",
            "skill": json.dumps({"audios": [{"codecType": 105, "sampleRate": "unknown", "channels": 1}]}),
        }
    }
    data = {"application": "tuya_smart", "username": "test", "api_host": "a1.tuyaus.com", "sid": "sid",
            "ecode": "ecode", "uid": "uid", "phone_device_id": "phone",
            "cameras": [{"camera_id": "camera", "local": {"local_key": "test-lan-key1234", "schema": []}}]}
    from unittest.mock import patch

    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=client):
        cameras = await TuyaCameraApi(None).async_prepare_local_media(data)
    assert cameras[0]["local"]["media_password"] == "test-media"
    assert "audio_codec" not in cameras[0]["local"]
