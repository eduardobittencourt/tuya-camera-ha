"""Small, typed facade over the vendored Tuya mobile client."""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .region import endpoint_for_api_host, endpoint_for_country_code
from .vendor.tuya_mobile import TuyaMobileApp, TuyaPasswordClient, get_mobile_app_profile
from .vendor.tuya_mobile.errors import TuyaMobileApiError, TuyaMobileTransportError
from .vendor.tuya_mobile.password_client import _business_error, _required_login

CAMERA_CATEGORIES = {"sp", "dghsxj"}
QR_TOKEN_CREATE_API = ("thing.m.user.qr.token.create", "1.0")
QR_TOKEN_USER_API = ("thing.m.user.qr.token.user.get", "1.0")
_QR_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,2048}$")


class QrLoginPendingError(TuyaMobileApiError):
    """The QR code has not been approved in the mobile app yet."""


class QrLoginExpiredError(TuyaMobileApiError):
    """The QR code expired or was rejected and must be regenerated."""


def _walk(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


@dataclass(frozen=True)
class CameraInfo:
    device_id: str
    name: str
    product_id: str = ""
    local_config: dict | None = field(default=None, repr=False)


@dataclass(frozen=True)
class QrLoginChallenge:
    application: str
    endpoint: str
    device_id: str = field(repr=False)
    token: str = field(repr=False)

    @property
    def qr_data(self) -> str:
        """Return the URI payload recognized by the Tuya Smart and Smart Life scanners."""
        return f"tuyaSmart--qrLogin?token={self.token}"


@dataclass(frozen=True)
class LoginResult:
    username: str
    sid: str
    ecode: str
    uid: str
    partner_identity: str
    endpoint: str
    api_host: str
    phone_device_id: str
    application: str
    country_code: str
    cameras: tuple[CameraInfo, ...]
    timezone: str = "UTC"
    indeterminate_device_ids: frozenset[str] = frozenset()


def _qr_error(response: Any, profile) -> TuyaMobileApiError | None:
    """Classify QR completion failures before falling back to generic business errors."""
    if not isinstance(response, dict):
        return TuyaMobileApiError("Tuya mobile qr login returned an unexpected response")
    if response.get("success") is False or response.get("errorCode"):
        code = str(response.get("errorCode") or response.get("code") or "unknown")
        message = str(response.get("errorMsg") or response.get("msg") or "")
        marker = f"{code}:{message}".upper()
        if any(item in marker for item in ("WAIT", "PENDING")):
            return QrLoginPendingError(f"Tuya mobile qr login pending ({code})")
        if any(item in marker for item in ("EXPIRE", "QR_LOGIN", "ILLEGAL_PARAM", "INVALID_TOKEN")):
            return QrLoginExpiredError(f"Tuya mobile qr login expired ({code})")
        return _business_error(response, "qr login", profile)
    if not isinstance(response.get("result"), dict):
        # Tuya returns {"success": True, "result": True} while awaiting mobile approval.
        return QrLoginPendingError("Tuya mobile qr login is awaiting approval")
    return None


class TuyaCameraApi:
    """Authenticate and discover devices using one explicit app namespace."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def async_login(
        self,
        username: str,
        password: str,
        country_code: str,
        application: str,
    ) -> LoginResult:
        selected = TuyaMobileApp(application)
        profile = get_mobile_app_profile(selected)
        client = TuyaPasswordClient.for_application(
            selected,
            self._session,
            username=username,
            endpoint=endpoint_for_country_code(country_code),
            max_login_attempts=1,
        )
        mobile_session = await client.login_with_password(password, country_code)
        return await self._async_finalize_login(
            client,
            selected,
            sid=mobile_session.sid,
            ecode=mobile_session.ecode or "",
            uid=mobile_session.uid or "",
            endpoint=mobile_session.endpoint,
            username=username.strip(),
            country_code=country_code,
            phone_device_id=profile.stable_device_id(username),
        )

    async def async_start_qr_login(
        self,
        application: str,
        *,
        endpoint: str,
        device_id: str | None = None,
    ) -> QrLoginChallenge:
        """Request a single QR login token from Tuya's mobile gateway."""
        selected = TuyaMobileApp(application)
        resolved_device_id = device_id or secrets.token_hex(22)
        client = TuyaPasswordClient.for_application(
            selected,
            self._session,
            username="",
            endpoint=endpoint,
            max_login_attempts=1,
        )
        client.device_id = resolved_device_id
        response = await client._mobile_call(*QR_TOKEN_CREATE_API, {})
        if error := _business_error(response, "qr token create", client.profile):
            raise error
        token = response.get("result") if isinstance(response, dict) else None
        if not isinstance(token, str) or not _QR_TOKEN_PATTERN.fullmatch(token):
            raise TuyaMobileApiError("Tuya mobile qr token create returned an invalid token")
        return QrLoginChallenge(
            application=selected.value,
            endpoint=endpoint,
            device_id=resolved_device_id,
            token=token,
        )

    async def async_complete_qr_login(
        self,
        challenge: QrLoginChallenge,
        *,
        country_code: str = "",
    ) -> LoginResult:
        """Exchange an approved QR token for a full mobile session and camera list."""
        selected = TuyaMobileApp(challenge.application)
        client = TuyaPasswordClient.for_application(
            selected,
            self._session,
            username="",
            endpoint=challenge.endpoint,
            max_login_attempts=1,
        )
        client.device_id = challenge.device_id
        response = await client._mobile_call(*QR_TOKEN_USER_API, {"token": challenge.token})
        if error := _qr_error(response, client.profile):
            raise error
        login = _required_login(response, "qr login", profile=client.profile)
        endpoint = challenge.endpoint
        if returned := client._endpoint_from_login(login):
            canonical = endpoint_for_api_host(urlsplit(returned).hostname or "")
            if canonical is None:
                raise TuyaMobileApiError("Tuya mobile qr login returned an untrusted API host")
            endpoint = canonical
        client.sid = str(login["sid"])
        client.ecode = str(login["ecode"])
        client.uid = str(login["uid"])
        client.login_result = dict(login)
        client.mobile_url = endpoint
        resolved_username = str(login.get("email") or login.get("username") or "").strip()
        resolved_country = str(login.get("phoneCode") or country_code or "").strip().lstrip("+")
        return await self._async_finalize_login(
            client,
            selected,
            sid=client.sid,
            ecode=client.ecode,
            uid=client.uid,
            endpoint=endpoint,
            username=resolved_username,
            country_code=resolved_country,
            phone_device_id=challenge.device_id,
        )

    async def _async_finalize_login(
        self,
        client,
        selected: TuyaMobileApp,
        *,
        sid: str,
        ecode: str,
        uid: str,
        endpoint: str,
        username: str,
        country_code: str,
        phone_device_id: str,
    ) -> LoginResult:
        try:
            user_info = await client._call("smartlife.m.user.info.get", {})
            indeterminate: set[str] = set()
            cameras = await self._async_discover_devices(client, indeterminate=indeterminate)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise TuyaMobileTransportError("Tuya mobile discovery request failed") from err
        login_data = getattr(client, "login_result", None) or {}
        partner = next(
            (
                str(item.get("partnerIdentity") or item.get("partnerId"))
                for item in _walk([login_data, user_info])
                if item.get("partnerIdentity") or item.get("partnerId")
            ),
            "",
        )
        cameras = [CameraInfo(camera.device_id, camera.name, camera.product_id,
                              await self.async_local_config(client, camera)) for camera in cameras]
        discovered_ids = {camera.device_id for camera in cameras}
        return LoginResult(
            username=username,
            sid=sid,
            ecode=ecode,
            uid=uid,
            partner_identity=partner,
            endpoint=endpoint,
            api_host=urlsplit(endpoint).hostname or "",
            phone_device_id=phone_device_id,
            application=selected.value,
            country_code=country_code,
            cameras=tuple(cameras),
            timezone=next(
                (
                    str(item.get("timezoneId") or item.get("timezone"))
                    for item in _walk([login_data, user_info])
                    if item.get("timezoneId") or item.get("timezone")
                ),
                "UTC",
            ),
            indeterminate_device_ids=frozenset(indeterminate - discovered_ids),
        )

    async def _async_discover_devices(
        self, client, indeterminate: set[str] | None = None,
    ) -> list[CameraInfo]:
        homes = await client._call("m.life.home.space.list", {})
        gids = {
            str(item.get("gid") or item.get("groupId") or item.get("homeId"))
            for item in _walk(homes)
            if item.get("gid") or item.get("groupId") or item.get("homeId")
        }
        devices: dict[str, CameraInfo] = {}
        for gid in gids:
            response = await client._call(
                "m.life.my.group.device.list", {"gid": gid}, version="2.2"
            )
            for item in _walk(response):
                category = str(item.get("category") or item.get("categoryCode") or "")
                device_id = item.get("devId") or item.get("deviceId")
                name = item.get("name") or item.get("deviceName")
                if not device_id or not name:
                    continue
                device_id = str(device_id)
                if category:
                    if category not in CAMERA_CATEGORIES:
                        continue
                else:
                    supported = await self._async_probe_webrtc(client, device_id)
                    if supported is None:
                        if indeterminate is not None:
                            indeterminate.add(device_id)
                        continue
                    if not supported:
                        continue
                devices[device_id] = CameraInfo(
                    device_id=device_id,
                    name=str(name),
                    product_id=str(item.get("productId") or item.get("productKey") or ""),
                )
        return sorted(devices.values(), key=lambda item: item.name.casefold())

    async def _async_probe_webrtc(self, client, device_id: str) -> bool | None:
        """Probe RTC capability when the device-list response omits category."""
        try:
            response = await client._call(
                "smartlife.m.rtc.config.get", {"devId": device_id}
            )
        except (RuntimeError, aiohttp.ClientError, TimeoutError):
            return None
        if not isinstance(response, dict):
            return False
        if response.get("success") is True and isinstance(response.get("result"), dict):
            return True
        return "p2pConfig" in response or "skill" in response

    async def async_local_config(self, client, camera: CameraInfo) -> dict | None:
        """Provision LAN credentials/schema only; never cache cloud DP states."""
        try:
            device = await client._call("thing.m.device.get", {"devId": camera.device_id}, version="4.1")
            device = device.get("result", device)
            if device.get("devId") != camera.device_id or not isinstance(device.get("localKey"), str):
                return None
            if len(device["localKey"].encode("latin1")) != 16:
                return None
            products = await client._call("tuya.m.device.ref.info.my.list", {}, version="2.0")
            product_id = camera.product_id or str(device.get("productId", ""))
            product = next((item for item in _walk(products)
                            if str(item.get("id", "")) == product_id and "schemaInfo" in item), {})
            schema = product.get("schemaInfo", {}).get("schema", [])
            if isinstance(schema, str):
                import json

                schema = json.loads(schema)
            if not isinstance(schema, list):
                return None
            # Only public DP definitions and the exact camera's LAN credentials.
            definitions = [{key: item[key] for key in ("id", "code", "mode", "property") if key in item}
                           for item in schema if isinstance(item, dict) and "id" in item and "code" in item]
            return {"local_key": device["localKey"], "mac": device.get("mac", ""), "schema": definitions}
        except (RuntimeError, ValueError, TypeError, AttributeError, aiohttp.ClientError, TimeoutError):
            return None

    async def async_prepare_local_controls(self, data: dict) -> tuple[list[dict], list[str]]:
        """Provision or retry LAN credentials; return cameras and any still-pending IDs."""
        client = TuyaPasswordClient.for_application(
            TuyaMobileApp(data["application"]), self._session, username=data["username"],
            endpoint=f"https://{data['api_host']}/api.json",
        )
        client.sid, client.ecode, client.uid = data["sid"], data["ecode"], data["uid"]
        client.device_id = data["phone_device_id"]
        pending_ids = set(data.get("local_refresh_pending") or ())
        cameras = []
        still_pending = []
        for camera in data["cameras"]:
            camera_id = camera["camera_id"]
            if pending_ids and camera_id not in pending_ids:
                cameras.append(camera)
                continue
            local = await self.async_local_config(
                client, CameraInfo(camera_id, camera["camera_name"], camera.get("product_id", "")),
            )
            if local:
                cameras.append({**camera, "local": local})
            else:
                cameras.append(camera)
                if camera_id in pending_ids:
                    still_pending.append(camera_id)
        return cameras, still_pending

    async def async_prepare_local_media(self, data: dict) -> list[dict]:
        """Provision media credentials once; never use cloud signaling here."""
        import json

        client = TuyaPasswordClient.for_application(
            TuyaMobileApp(data["application"]), self._session, username=data["username"],
            endpoint=f"https://{data['api_host']}/api.json",
        )
        client.sid, client.ecode, client.uid = data["sid"], data["ecode"], data["uid"]
        client.device_id = data["phone_device_id"]
        cameras = []
        for camera in data["cameras"]:
            local = dict(camera.get("local") or {})
            if local.get("local_key") and not local.get("media_password"):
                try:
                    response = await client._call("m.ipc.v4.rtc.config.get", {"devId": camera["camera_id"]}, version="1.0")
                    response = response.get("result", response)
                    password = response.get("password")
                    if isinstance(password, str) and password:
                        local["media_password"] = password
                    skill = response.get("skill")
                    if isinstance(skill, str):
                        skill = json.loads(skill)
                    if isinstance(skill, dict):
                        audio = next(iter(skill.get("audios", [])), {})
                        codec = {101: "L16", 105: "PCMU", 106: "PCMA"}.get(audio.get("codecType"))
                        if codec:
                            rate = _positive_int(audio.get("sampleRate"), 8000)
                            channels = _positive_int(audio.get("channels"), 1)
                            if rate is not None and channels is not None:
                                local["audio_codec"] = f"{codec}/{rate}/{channels}"
                except (RuntimeError, ValueError, TypeError, AttributeError, aiohttp.ClientError, TimeoutError):
                    pass
            cameras.append({**camera, **({"local": local} if local else {})})
        return cameras


def _positive_int(value, default: int) -> int | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return None
        return parsed if parsed > 0 else None
    return None
