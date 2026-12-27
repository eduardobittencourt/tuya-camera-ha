from dataclasses import replace
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_camera.api import (
    CameraInfo,
    LoginResult,
    QrLoginChallenge,
    QrLoginExpiredError,
    QrLoginPendingError,
)
from custom_components.tuya_camera.config_flow import entry_data
from custom_components.tuya_camera.const import DOMAIN
from custom_components.tuya_camera.vendor.tuya_mobile.errors import (
    TuyaMobileInvalidAuth,
    TuyaMobileProfileExpired,
    TuyaMobileTransportError,
)

LOGIN = LoginResult(
    username="example@example.invalid", sid="test-session", ecode="test-ecode", uid="account",
    partner_identity="partner", endpoint="https://a1.tuyaus.com/api.json", api_host="a1.tuyaus.com",
    phone_device_id="phone", application="tuya_smart", country_code="55",
    cameras=(CameraInfo("one", "Kitchen"), CameraInfo("two", "Doorbell")), timezone="America/Sao_Paulo",
)
INPUT = {"username": LOGIN.username, "password": "never-persist-this", "country_code": "+55",
         "application": "tuya_smart"}
QR_CHALLENGE = QrLoginChallenge(
    application="tuya_smart",
    endpoint="https://a1.tuyaus.com/api.json",
    device_id="device-123",
    token="AZtoken123",
)


async def test_qr_login_creates_all_cameras_without_password(hass):
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               return_value=QR_CHALLENGE) as start_qr, \
         patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_complete_qr_login",
               return_value=LOGIN) as complete_qr, \
         patch("custom_components.tuya_camera.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        assert result["type"] is FlowResultType.MENU
        assert result["menu_options"] == ["qr", "password"]

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "qr"})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "qr"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"application": "tuya_smart", "region": "americas"},
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "qr_scan"
        start_qr.assert_awaited_once_with(
            "tuya_smart", endpoint="https://a1.tuyaus.com/api.json", device_id=None,
        )

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(result["data"]["cameras"]) == 2
    assert result["data"]["timezone"] == "America/Sao_Paulo"
    assert "password" not in result["data"]
    complete_qr.assert_awaited_once_with(QR_CHALLENGE, country_code="")


async def test_qr_setup_surfaces_start_error_without_leaking_details(hass):
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               side_effect=TuyaMobileTransportError("private host detail")):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "qr"})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"application": "smart_life", "region": "europe"},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "qr"
    assert result["errors"] == {"base": "cannot_connect"}
    assert "private host detail" not in str(result)


async def test_qr_scan_pending_keeps_qr_and_expired_refreshes_qr(hass):
    refreshed = replace(QR_CHALLENGE, token="AZtoken456")
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               side_effect=[QR_CHALLENGE, refreshed]) as start_qr, \
         patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_complete_qr_login",
               side_effect=[QrLoginPendingError("wait"), QrLoginExpiredError("expired"), LOGIN]), \
         patch("custom_components.tuya_camera.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "qr"})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"application": "tuya_smart", "region": "americas"},
        )
        # First submit before approval keeps the same challenge.
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "qr_scan"
        assert result["errors"] == {"base": "qr_not_approved"}
        assert start_qr.await_count == 1

        # Expired token refreshes the QR code automatically.
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "qr_scan"
        assert result["errors"] == {"base": "qr_expired"}
        assert start_qr.await_count == 2

        # Final submit completes entry creation.
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_qr_scan_handles_refresh_failure_and_no_devices(hass):
    no_cameras = replace(LOGIN, cameras=())
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               side_effect=[QR_CHALLENGE, TuyaMobileTransportError("offline")]), \
         patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_complete_qr_login",
               side_effect=[QrLoginExpiredError("expired"), no_cameras]):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "qr"})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"application": "tuya_smart", "region": "americas"},
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["errors"] == {"base": "cannot_connect"}

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["errors"] == {"base": "no_devices"}


async def test_qr_reauth_reuses_saved_app_host_and_device_id(hass):
    existing = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="tuya_smart_account",
        data={**entry_data(LOGIN), "confirmed_entities_policy": 1},
    )
    existing.add_to_hass(hass)
    refreshed = replace(LOGIN, sid="qr-session", ecode="qr-ecode", username="", country_code="")
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               return_value=QR_CHALLENGE) as start_qr, \
         patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_complete_qr_login",
               return_value=refreshed) as complete_qr, \
         patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reauth", "entry_id": existing.entry_id}, data=existing.data,
        )
        assert result["type"] is FlowResultType.MENU
        assert result["menu_options"] == ["reauth_qr", "reauth_password"]

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_qr"})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "qr_scan"
        start_qr.assert_awaited_once_with(
            "tuya_smart", endpoint="https://a1.tuyaus.com/api.json", device_id="phone",
        )

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert existing.data["sid"] == "qr-session"
    assert existing.data["username"] == LOGIN.username
    assert existing.data["country_code"] == LOGIN.country_code
    assert existing.data["confirmed_entities_policy"] == 1
    complete_qr.assert_awaited_once_with(QR_CHALLENGE, country_code="55")
    reload.assert_awaited_once_with(existing.entry_id)


async def test_qr_reauth_rejects_different_account_and_aborts_on_start_error(hass):
    existing = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="tuya_smart_account",
        data={**entry_data(LOGIN), "api_host": "unknown.example.invalid"},
    )
    existing.add_to_hass(hass)

    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               return_value=QR_CHALLENGE) as start_qr, \
         patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_complete_qr_login",
               return_value=replace(LOGIN, uid="other")):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reauth", "entry_id": existing.entry_id}, data=existing.data,
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_qr"})
        # Unknown api_host falls back to country_code routing.
        start_qr.assert_awaited_once_with(
            "tuya_smart", endpoint="https://a1.tuyaus.com/api.json", device_id="phone",
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"

    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               side_effect=TuyaMobileProfileExpired("rotated")):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": existing.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_qr"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "profile_expired"


async def test_qr_reconfigure_preserves_indeterminate_camera_and_reports_no_devices(hass):
    existing_data = entry_data(LOGIN)
    existing_data["cameras"][1]["local"] = {"local_key": "keep-this-local!"}
    existing = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=existing_data)
    existing.add_to_hass(hass)

    no_cameras = replace(LOGIN, cameras=())
    partial = replace(
        LOGIN,
        cameras=(LOGIN.cameras[0],),
        indeterminate_device_ids=frozenset({"two", "unknown-light"}),
    )
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               return_value=QR_CHALLENGE), \
         patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_complete_qr_login",
               side_effect=[no_cameras, partial]), \
         patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": existing.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_qr"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "no_devices"}

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert [camera["camera_id"] for camera in existing.data["cameras"]] == ["one", "two"]
    assert existing.data["cameras"][1]["local"] == {"local_key": "keep-this-local!"}
    reload.assert_awaited_once_with(existing.entry_id)


async def test_login_creates_all_cameras_and_never_stores_password(hass):
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_login", return_value=LOGIN), \
         patch("custom_components.tuya_camera.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        assert result["type"] is FlowResultType.MENU
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "password"})
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(result["flow_id"], INPUT)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(result["data"]["cameras"]) == 2
    assert result["data"]["timezone"] == "America/Sao_Paulo"
    assert "password" not in result["data"]
    assert INPUT["password"] not in str(result["data"])


async def test_invalid_authentication_is_shown_without_error_details(hass):
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_login",
               side_effect=TuyaMobileInvalidAuth("private response body")):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "password"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert "private response" not in str(result)


async def test_existing_account_is_not_created_twice(hass):
    existing = MockConfigEntry(domain=DOMAIN, unique_id="tuya_smart_account", data={})
    existing.add_to_hass(hass)
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_login", return_value=LOGIN):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "password"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauthentication_replaces_session_and_reloads_without_password(hass):
    existing = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account",
                               data={**entry_data(LOGIN), "confirmed_entities_policy": 1})
    existing.add_to_hass(hass)
    refreshed = replace(LOGIN, sid="new-session", ecode="new-ecode")
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_login", return_value=refreshed), \
         patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reauth", "entry_id": existing.entry_id}, data=existing.data,
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_password"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert existing.data["sid"] == "new-session"
    assert existing.data["confirmed_entities_policy"] == 1
    assert "password" not in existing.data
    reload.assert_awaited_once_with(existing.entry_id)


async def test_reauthentication_rejects_a_different_account(hass):
    existing = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=entry_data(LOGIN))
    existing.add_to_hass(hass)
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_login",
               return_value=replace(LOGIN, uid="different")):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reauth", "entry_id": existing.entry_id}, data=existing.data,
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_password"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], INPUT)
    assert result["reason"] == "wrong_account"
    assert existing.data["sid"] == LOGIN.sid


async def test_reconfigure_preserves_previously_configured_camera_on_probe_failure(hass):
    existing_data = entry_data(LOGIN)
    existing_data["cameras"][1]["local"] = {"local_key": "keep-this-local!"}
    existing = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=existing_data)
    existing.add_to_hass(hass)

    # Camera "one" succeeds, camera "two" had a failed RTC probe, and "unknown-light" is not a camera.
    partial = replace(
        LOGIN,
        cameras=(LOGIN.cameras[0],),
        indeterminate_device_ids=frozenset({"two", "unknown-light"}),
    )
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_login", return_value=partial), \
         patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": existing.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_password"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert [camera["camera_id"] for camera in existing.data["cameras"]] == ["one", "two"]
    assert existing.data["cameras"][1]["local"] == {"local_key": "keep-this-local!"}
    reload.assert_awaited_once_with(existing.entry_id)


async def test_reconfigure_ignores_indeterminate_non_cameras_and_drops_removed_camera(hass):
    existing = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=entry_data(LOGIN))
    existing.add_to_hass(hass)

    # Only camera "one" remains; "two" is gone and "unknown-light" is an unrelated probe error.
    refreshed = replace(
        LOGIN,
        cameras=(LOGIN.cameras[0],),
        indeterminate_device_ids=frozenset({"unknown-light"}),
    )
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_login", return_value=refreshed), \
         patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": existing.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_password"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert [camera["camera_id"] for camera in existing.data["cameras"]] == ["one"]


async def test_reauth_preserves_saved_local_config_when_local_bootstrap_returns_none(hass):
    existing_data = entry_data(LOGIN)
    existing_data["cameras"][0]["local"] = {"local_key": "keep-saved-key12", "mac": "aa:bb", "schema": []}
    existing_data["cameras"][1]["local"] = {"local_key": "old-key-12345678", "mac": "cc:dd", "schema": []}
    existing = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=existing_data)
    existing.add_to_hass(hass)

    # Camera "one" missed local bootstrap (local_config=None), while camera "two" refreshed cleanly.
    refreshed = replace(
        LOGIN,
        cameras=(
            CameraInfo("one", "Kitchen"),
            CameraInfo("two", "Doorbell", local_config={"local_key": "new-key-12345678", "mac": "cc:dd", "schema": []}),
        ),
    )
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               return_value=QR_CHALLENGE), \
         patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_complete_qr_login",
               return_value=refreshed), \
         patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reauth", "entry_id": existing.entry_id}, data=existing.data,
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_qr"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert existing.data["cameras"][0]["local"] == {"local_key": "keep-saved-key12", "mac": "aa:bb", "schema": []}
    assert existing.data["cameras"][1]["local"] == {"local_key": "new-key-12345678", "mac": "cc:dd", "schema": []}
    assert existing.data["local_controls_initialized"] is True
    assert existing.data["local_refresh_pending"] == ["one"]


async def test_reauth_preserves_pending_refresh_ids_for_indeterminate_cameras(hass):
    existing_data = {**entry_data(LOGIN), "local_refresh_pending": ["two", "removed"]}
    existing_data["cameras"][1]["local"] = {"local_key": "keep-saved-key12", "mac": "cc:dd", "schema": []}
    existing = MockConfigEntry(domain=DOMAIN, version=2, unique_id="tuya_smart_account", data=existing_data)
    existing.add_to_hass(hass)

    # Camera "one" refreshed cleanly, camera "two" was indeterminate (must stay pending), "removed" is gone.
    partial = replace(
        LOGIN,
        cameras=(
            CameraInfo("one", "Kitchen", local_config={"local_key": "new-key-12345678", "mac": "aa:bb", "schema": []}),
        ),
        indeterminate_device_ids=frozenset({"two"}),
    )
    with patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_start_qr_login",
               return_value=QR_CHALLENGE), \
         patch("custom_components.tuya_camera.config_flow.TuyaCameraApi.async_complete_qr_login",
               return_value=partial), \
         patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": existing.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reauth_qr"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert [camera["camera_id"] for camera in existing.data["cameras"]] == ["one", "two"]
    assert existing.data["local_controls_initialized"] is True
    assert existing.data["local_refresh_pending"] == ["two"]
