"""UI-driven account setup and reauthentication without persisting passwords."""
from __future__ import annotations

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    QrCodeSelector,
    QrCodeSelectorConfig,
    QrErrorCorrectionLevel,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
)

from .api import (
    LoginResult,
    QrLoginChallenge,
    QrLoginExpiredError,
    QrLoginPendingError,
    TuyaCameraApi,
)
from .const import (
    CONF_API_HOST,
    CONF_APPLICATION,
    CONF_CAMERAS,
    CONF_COUNTRY_CODE,
    CONF_ECODE,
    CONF_PARTNER,
    CONF_PHONE_DEVICE_ID,
    CONF_REGION,
    CONF_SID,
    CONF_TIMEZONE,
    CONF_UID,
    DEFAULT_APPLICATION,
    DEFAULT_COUNTRY_CODE,
    DEFAULT_REGION,
    DOMAIN,
)
from .region import (
    REGION_ENDPOINTS,
    endpoint_for_api_host,
    endpoint_for_country_code,
    endpoint_for_region,
)
from .vendor.tuya_mobile.errors import (
    TuyaMobileAccountLocked,
    TuyaMobileCaptchaRequired,
    TuyaMobileInvalidAuth,
    TuyaMobileMFARequired,
    TuyaMobileProfileExpired,
    TuyaMobileTransportError,
)

_APP_SELECTOR = SelectSelector(
    SelectSelectorConfig(options=[
        SelectOptionDict(value="tuya_smart", label="Tuya Smart"),
        SelectOptionDict(value="smart_life", label="Smart Life"),
    ])
)
_REGION_SELECTOR = SelectSelector(
    SelectSelectorConfig(options=list(REGION_ENDPOINTS), translation_key="region")
)


def _credentials_schema(data: dict | None = None) -> vol.Schema:
    defaults = data or {}
    return vol.Schema({
        vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_COUNTRY_CODE, default=defaults.get(CONF_COUNTRY_CODE, DEFAULT_COUNTRY_CODE)): str,
        vol.Required(CONF_APPLICATION, default=defaults.get(CONF_APPLICATION, DEFAULT_APPLICATION)): _APP_SELECTOR,
    })


def _qr_setup_schema(data: dict | None = None) -> vol.Schema:
    defaults = data or {}
    return vol.Schema({
        vol.Required(CONF_APPLICATION, default=defaults.get(CONF_APPLICATION, DEFAULT_APPLICATION)): _APP_SELECTOR,
        vol.Required(CONF_REGION, default=defaults.get(CONF_REGION, DEFAULT_REGION)): _REGION_SELECTOR,
    })


def _qr_scan_schema(qr_data: str) -> vol.Schema:
    return vol.Schema({
        vol.Optional("qr_code"): QrCodeSelector(
            QrCodeSelectorConfig(
                data=qr_data,
                scale=5,
                error_correction_level=QrErrorCorrectionLevel.QUARTILE,
            )
        ),
    })


def _flow_error(error: Exception) -> str:
    for error_type, key in (
        (QrLoginPendingError, "qr_not_approved"),
        (QrLoginExpiredError, "qr_expired"),
        (TuyaMobileInvalidAuth, "invalid_auth"),
        (TuyaMobileAccountLocked, "account_locked"),
        (TuyaMobileCaptchaRequired, "captcha_required"),
        (TuyaMobileMFARequired, "mfa_required"),
        (TuyaMobileProfileExpired, "profile_expired"),
        (TuyaMobileTransportError, "cannot_connect"),
    ):
        if isinstance(error, error_type):
            return key
    return "unknown"


def entry_data(login: LoginResult) -> dict:
    return {
        CONF_USERNAME: login.username, CONF_COUNTRY_CODE: login.country_code, CONF_APPLICATION: login.application,
        CONF_SID: login.sid, CONF_ECODE: login.ecode, CONF_UID: login.uid,
        CONF_PARTNER: login.partner_identity, CONF_API_HOST: login.api_host,
        CONF_PHONE_DEVICE_ID: login.phone_device_id, CONF_TIMEZONE: login.timezone,
        "local_controls_initialized": True,
        CONF_CAMERAS: [{"camera_id": item.device_id, "camera_name": item.name, "product_id": item.product_id,
                        **({"local": item.local_config} if item.local_config else {})}
                       for item in login.cameras],
    }


def _preserved_indeterminate_cameras(
    previous_cameras: list[dict],
    indeterminate_ids: frozenset[str],
    discovered_ids: set[str],
) -> list[dict]:
    if not indeterminate_ids:
        return []
    return [
        dict(camera)
        for camera in previous_cameras
        if isinstance(camera, dict)
        and camera.get("camera_id") in indeterminate_ids
        and camera["camera_id"] not in discovered_ids
    ]


def _merge_previous_cameras(
    data: dict,
    previous_cameras: list[dict],
    indeterminate_ids: frozenset[str],
    previous_pending: list[str] | tuple[str, ...] = (),
) -> dict:
    """Preserve saved LAN config on transient bootstrap failure and keep indeterminate cameras."""
    previous_by_id = {
        camera["camera_id"]: camera
        for camera in previous_cameras
        if isinstance(camera, dict) and camera.get("camera_id")
    }
    previous_pending_ids = set(previous_pending)
    merged: list[dict] = []
    pending_refresh: list[str] = []
    for camera in data[CONF_CAMERAS]:
        previous = previous_by_id.get(camera["camera_id"])
        if "local" not in camera and previous and isinstance(previous.get("local"), dict):
            merged.append({**camera, "local": dict(previous["local"])})
            pending_refresh.append(camera["camera_id"])
        else:
            merged.append(camera)
    preserved = _preserved_indeterminate_cameras(
        previous_cameras, indeterminate_ids, {camera["camera_id"] for camera in merged},
    )
    merged.extend(preserved)
    pending_refresh.extend(
        camera["camera_id"] for camera in preserved if camera["camera_id"] in previous_pending_ids
    )
    updated = {**data, CONF_CAMERAS: merged}
    if pending_refresh:
        updated["local_refresh_pending"] = pending_refresh
    return updated


class TuyaCameraConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """One entry per Tuya account, with all discovered cameras."""

    VERSION = 2

    def __init__(self) -> None:
        self._qr_challenge: QrLoginChallenge | None = None

    def _api(self) -> TuyaCameraApi:
        return TuyaCameraApi(async_get_clientsession(self.hass))

    async def _login(self, user_input: dict) -> LoginResult:
        return await self._api().async_login(
            user_input[CONF_USERNAME].strip(), user_input[CONF_PASSWORD],
            user_input[CONF_COUNTRY_CODE].strip().lstrip("+"), user_input[CONF_APPLICATION],
        )

    async def _start_qr(
        self, application: str, endpoint: str, *, device_id: str | None = None,
    ) -> QrLoginChallenge:
        return await self._api().async_start_qr_login(
            application, endpoint=endpoint, device_id=device_id,
        )

    async def _complete_qr(self, challenge: QrLoginChallenge, *, country_code: str = "") -> LoginResult:
        return await self._api().async_complete_qr_login(challenge, country_code=country_code)

    @staticmethod
    def _validate(login: LoginResult, cameras: tuple | list | None = None) -> str | None:
        if not all((login.partner_identity, login.sid, login.ecode, login.uid)):
            return "incomplete_session"
        if not (login.cameras if cameras is None else cameras):
            return "no_devices"
        return None

    def _reauth_entry(self):
        if self.source not in (config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE):
            return None
        entry_id = self.context.get("entry_id")
        return self.hass.config_entries.async_get_entry(entry_id) if entry_id else None

    async def _finish_new_entry(self, login: LoginResult):
        await self.async_set_unique_id(f"{login.application}_{login.uid}")
        self._abort_if_unique_id_configured()
        if any(
            entry.data.get(CONF_UID) == login.uid and entry.data.get(CONF_APPLICATION) == login.application
            for entry in self._async_current_entries()
        ):
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(title="Tuya cameras", data=entry_data(login))

    def _build_reauth_data(self, entry, login: LoginResult) -> tuple[dict | None, str | None]:
        if login.uid != entry.data[CONF_UID] or login.application != entry.data[CONF_APPLICATION]:
            return None, "wrong_account"
        data = entry_data(login)
        if not data[CONF_USERNAME] and entry.data.get(CONF_USERNAME):
            data[CONF_USERNAME] = entry.data[CONF_USERNAME]
        if not data[CONF_COUNTRY_CODE] and entry.data.get(CONF_COUNTRY_CODE):
            data[CONF_COUNTRY_CODE] = entry.data[CONF_COUNTRY_CODE]
        data = _merge_previous_cameras(
            data,
            entry.data.get(CONF_CAMERAS, []),
            login.indeterminate_device_ids,
            entry.data.get("local_refresh_pending") or (),
        )
        if error := self._validate(login, cameras=data[CONF_CAMERAS]):
            return None, error
        if entry.data.get("confirmed_entities_policy"):
            data["confirmed_entities_policy"] = entry.data["confirmed_entities_policy"]
        return data, None

    async def async_step_user(self, _user_input=None):
        return self.async_show_menu(step_id="user", menu_options=["qr", "password"])

    async def async_step_qr(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                self._qr_challenge = await self._start_qr(
                    user_input[CONF_APPLICATION],
                    endpoint_for_region(user_input[CONF_REGION]),
                )
            except Exception as err:  # noqa: BLE001 - map errors without logging credential-bearing details
                errors["base"] = _flow_error(err)
            else:
                return await self.async_step_qr_scan()
        return self.async_show_form(
            step_id="qr", data_schema=_qr_setup_schema(user_input), errors=errors,
        )

    def _reauth_result(self, entry, login: LoginResult) -> tuple[dict | None, str | None]:
        data, err_key = self._build_reauth_data(entry, login)
        if err_key == "wrong_account":
            return self.async_abort(reason="wrong_account"), None
        if err_key is not None:
            return None, err_key
        return self.async_update_reload_and_abort(entry, data=data), None

    async def _async_refresh_expired_qr(self, challenge: QrLoginChallenge) -> tuple[QrLoginChallenge, str]:
        try:
            refreshed = await self._start_qr(
                challenge.application, challenge.endpoint, device_id=challenge.device_id,
            )
        except Exception as refresh_err:  # noqa: BLE001 - UI boundary preserves secrets
            return challenge, _flow_error(refresh_err)
        self._qr_challenge = refreshed
        return refreshed, "qr_expired"

    async def _async_complete_qr_submission(
        self, challenge: QrLoginChallenge, entry,
    ) -> tuple[dict | None, QrLoginChallenge, str | None]:
        country_code = entry.data.get(CONF_COUNTRY_CODE, "") if entry is not None else ""
        try:
            login = await self._complete_qr(challenge, country_code=country_code)
        except QrLoginExpiredError:
            refreshed, err_key = await self._async_refresh_expired_qr(challenge)
            return None, refreshed, err_key
        except Exception as err:  # noqa: BLE001 - UI boundary preserves secrets
            return None, challenge, _flow_error(err)
        if entry is not None:
            result, err_key = self._reauth_result(entry, login)
            return result, challenge, err_key
        if error := self._validate(login):
            return None, challenge, error
        return await self._finish_new_entry(login), challenge, None

    async def async_step_qr_scan(self, user_input=None):
        challenge = self._qr_challenge
        if challenge is None:
            return self.async_abort(reason="incomplete_session")
        is_reauth = self.source in (config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE)
        entry = self._reauth_entry()
        if is_reauth and entry is None:
            return self.async_abort(reason="incomplete_session")
        errors = {}
        if user_input is not None:
            result, challenge, err_key = await self._async_complete_qr_submission(challenge, entry)
            if result is not None:
                return result
            if err_key is not None:
                errors["base"] = err_key
        return self.async_show_form(
            step_id="qr_scan", data_schema=_qr_scan_schema(challenge.qr_data), errors=errors,
        )

    async def async_step_password(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                login = await self._login(user_input)
            except Exception as err:  # noqa: BLE001 - map errors without logging credential-bearing details
                errors["base"] = _flow_error(err)
            else:
                if error := self._validate(login):
                    errors["base"] = error
                else:
                    return await self._finish_new_entry(login)
        return self.async_show_form(
            step_id="password", data_schema=_credentials_schema(user_input), errors=errors,
        )

    async def async_step_reauth(self, _entry_data):
        return await self.async_step_reauth_confirm()

    async def async_step_reconfigure(self, _user_input=None):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, _user_input=None):
        if self._reauth_entry() is None:
            return self.async_abort(reason="incomplete_session")
        return self.async_show_menu(
            step_id="reauth_confirm", menu_options=["reauth_qr", "reauth_password"],
        )

    async def async_step_reauth_qr(self, _user_input=None):
        entry = self._reauth_entry()
        if entry is None:
            return self.async_abort(reason="incomplete_session")
        endpoint = endpoint_for_api_host(entry.data.get(CONF_API_HOST, "")) or endpoint_for_country_code(
            entry.data.get(CONF_COUNTRY_CODE, DEFAULT_COUNTRY_CODE)
        )
        try:
            self._qr_challenge = await self._start_qr(
                entry.data[CONF_APPLICATION],
                endpoint,
                device_id=entry.data.get(CONF_PHONE_DEVICE_ID),
            )
        except Exception as err:  # noqa: BLE001 - UI boundary preserves secrets
            return self.async_abort(reason=_flow_error(err))
        return await self.async_step_qr_scan()

    async def async_step_reauth_password(self, user_input=None):
        entry = self._reauth_entry()
        if entry is None:
            return self.async_abort(reason="incomplete_session")
        errors = {}
        if user_input is not None:
            try:
                login = await self._login(user_input)
            except Exception as err:  # noqa: BLE001 - UI boundary preserves secrets
                errors["base"] = _flow_error(err)
            else:
                result, err_key = self._reauth_result(entry, login)
                if result is not None:
                    return result
                errors["base"] = err_key
        return self.async_show_form(
            step_id="reauth_password", data_schema=_credentials_schema(entry.data), errors=errors,
        )
