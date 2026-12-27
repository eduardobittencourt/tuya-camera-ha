import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from custom_components.tuya_camera.api import (
    CameraInfo,
    QrLoginChallenge,
    QrLoginExpiredError,
    QrLoginPendingError,
    TuyaCameraApi,
)
from custom_components.tuya_camera.vendor.tuya_mobile.errors import (
    TuyaMobileApiError,
    TuyaMobileProfileExpired,
    TuyaMobileTransportError,
)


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


def test_qr_challenge_hides_secrets_from_repr_and_formats_uri():
    challenge = QrLoginChallenge(
        application="tuya_smart",
        endpoint="https://a1.tuyaus.com/api.json",
        device_id="secret-device-id",
        token="AZsecretToken",
    )
    assert challenge.qr_data == "tuyaSmart--qrLogin?token=AZsecretToken"
    rendered = repr(challenge)
    assert "AZsecretToken" not in rendered
    assert "secret-device-id" not in rendered


async def test_start_qr_login_returns_challenge_and_preserves_device_id():
    client = SimpleNamespace(profile=None, device_id="", _mobile_call=AsyncMock(return_value={
        "success": True, "result": "AZ1798token_ok-1",
    }))
    api = TuyaCameraApi(None)
    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=client):
        generated = await api.async_start_qr_login("tuya_smart", endpoint="https://a1.tuyaus.com/api.json")
        preserved = await api.async_start_qr_login(
            "smart_life", endpoint="https://a1.tuyaeu.com/api.json", device_id="existing-device-id",
        )
    assert generated.token == "AZ1798token_ok-1"
    assert len(generated.device_id) == 44
    assert preserved.device_id == "existing-device-id"
    assert preserved.application == "smart_life"
    assert preserved.endpoint == "https://a1.tuyaeu.com/api.json"


async def test_start_qr_login_rejects_business_errors_and_invalid_tokens():
    api = TuyaCameraApi(None)
    client = SimpleNamespace(profile=None, device_id="", _mobile_call=AsyncMock(return_value={
        "success": False, "errorCode": "SIGN_INVALID", "errorMsg": "bad sign",
    }))
    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=client), \
         pytest.raises(TuyaMobileProfileExpired):
        await api.async_start_qr_login("tuya_smart", endpoint="https://a1.tuyaus.com/api.json")

    bad_token_client = SimpleNamespace(profile=None, device_id="", _mobile_call=AsyncMock(return_value={
        "success": True, "result": "bad token with spaces!",
    }))
    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=bad_token_client), \
         pytest.raises(TuyaMobileApiError):
        await api.async_start_qr_login("tuya_smart", endpoint="https://a1.tuyaus.com/api.json")


async def test_complete_qr_login_returns_full_session_and_cameras():
    class QrClient(FakeClient):
        profile = None
        device_id = ""
        sid = ecode = uid = None
        login_result = None
        mobile_url = ""

        @staticmethod
        def _endpoint_from_login(result):
            url = (result.get("domain") or {}).get("mobileApiUrl")
            return url.rstrip("/") + "/api.json" if url else None

        async def _mobile_call(self, action, version, payload):
            assert action == "thing.m.user.qr.token.user.get"
            assert version == "1.0"
            assert payload == {"token": "AZok"}
            return {
                "success": True,
                "result": {
                    "sid": "qr-sid",
                    "ecode": "qr-ecode",
                    "uid": "qr-uid",
                    "partnerIdentity": "qr-partner",
                    "email": "user@example.invalid",
                    "phoneCode": "55",
                    "timezoneId": "America/Sao_Paulo",
                    "domain": {"mobileApiUrl": "https://a1.tuyaus.com"},
                },
            }

        async def _call(self, action, payload, version=None):
            if action == "smartlife.m.user.info.get":
                return {"result": {"partnerIdentity": "qr-partner"}}
            return await super()._call(action, payload, version=version)

    challenge = QrLoginChallenge(
        application="tuya_smart",
        endpoint="https://a1.tuyaus.com/api.json",
        device_id="device-44",
        token="AZok",
    )
    api = TuyaCameraApi(None)
    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=QrClient()), \
         patch.object(api, "async_local_config", AsyncMock(return_value=None)):
        result = await api.async_complete_qr_login(challenge)
    assert result.sid == "qr-sid"
    assert result.ecode == "qr-ecode"
    assert result.uid == "qr-uid"
    assert result.partner_identity == "qr-partner"
    assert result.username == "user@example.invalid"
    assert result.country_code == "55"
    assert result.phone_device_id == "device-44"
    assert result.api_host == "a1.tuyaus.com"
    assert result.timezone == "America/Sao_Paulo"
    assert [camera.device_id for camera in result.cameras] == ["camera-2", "camera-1"]


@pytest.mark.parametrize(
    ("response", "expected_error"),
    [
        ({"success": True, "result": True}, QrLoginPendingError),
        ({"success": False, "errorCode": "WAIT_SCAN", "errorMsg": "pending"}, QrLoginPendingError),
        ({"success": False, "errorCode": "USER_QR_LOGIN_TOKEN_EXPIRE", "errorMsg": "expired"}, QrLoginExpiredError),
        ({"success": False, "errorCode": "ILLEGAL_PARAM_ERROR", "errorMsg": "invalid"}, QrLoginExpiredError),
        ({"success": False, "errorCode": "SIGN_INVALID", "errorMsg": "bad sign"}, TuyaMobileProfileExpired),
        ("unexpected", TuyaMobileApiError),
    ],
)
async def test_complete_qr_login_classifies_pending_expired_and_error_responses(response, expected_error):
    client = SimpleNamespace(profile=None, device_id="", _mobile_call=AsyncMock(return_value=response))
    challenge = QrLoginChallenge("tuya_smart", "https://a1.tuyaus.com/api.json", "dev", "AZtok")
    api = TuyaCameraApi(None)
    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=client), \
         pytest.raises(expected_error):
        await api.async_complete_qr_login(challenge)


async def test_complete_qr_login_rejects_untrusted_mobile_api_host():
    call_mock = AsyncMock()
    client = SimpleNamespace(
        profile=None,
        device_id="",
        sid=None,
        ecode=None,
        uid=None,
        login_result=None,
        mobile_url="",
        _endpoint_from_login=staticmethod(lambda result: (result.get("domain") or {}).get("mobileApiUrl")),
        _mobile_call=AsyncMock(return_value={
            "success": True,
            "result": {
                "sid": "qr-sid",
                "ecode": "qr-ecode",
                "uid": "qr-uid",
                "partnerIdentity": "qr-partner",
                "domain": {"mobileApiUrl": "https://untrusted.example.invalid"},
            },
        }),
        _call=call_mock,
    )
    challenge = QrLoginChallenge("tuya_smart", "https://a1.tuyaus.com/api.json", "dev", "AZtok")
    api = TuyaCameraApi(None)
    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=client), \
         pytest.raises(TuyaMobileApiError, match="untrusted API host"):
        await api.async_complete_qr_login(challenge)
    call_mock.assert_not_awaited()


async def test_finalize_login_normalizes_discovery_transport_errors():
    client = SimpleNamespace(
        profile=None,
        device_id="",
        sid=None,
        ecode=None,
        uid=None,
        login_result=None,
        mobile_url="",
        _endpoint_from_login=staticmethod(lambda _result: None),
        _mobile_call=AsyncMock(return_value={
            "success": True,
            "result": {"sid": "qr-sid", "ecode": "qr-ecode", "uid": "qr-uid", "partnerIdentity": "qr-partner"},
        }),
        _call=AsyncMock(side_effect=aiohttp.ClientError("network down")),
    )
    challenge = QrLoginChallenge("tuya_smart", "https://a1.tuyaus.com/api.json", "dev", "AZtok")
    api = TuyaCameraApi(None)
    with patch("custom_components.tuya_camera.api.TuyaPasswordClient.for_application", return_value=client), \
         pytest.raises(TuyaMobileTransportError):
        await api.async_complete_qr_login(challenge)
