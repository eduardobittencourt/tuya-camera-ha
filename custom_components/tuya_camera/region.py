"""Route a Tuya account to the same data center as its mobile-app country."""
from __future__ import annotations

from urllib.parse import urlsplit

REGION_ENDPOINTS: dict[str, str] = {
    "americas": "https://a1.tuyaus.com/api.json",
    "europe": "https://a1.tuyaeu.com/api.json",
    "asia_pacific": "https://a1-sg.iotbing.com/api.json",
    "india": "https://a1.tuyain.com/api.json",
    "china": "https://a1.tuyacn.com/api.json",
}
_HOST_ENDPOINTS: dict[str, str] = {
    host: endpoint
    for endpoint in REGION_ENDPOINTS.values()
    if (host := urlsplit(endpoint).hostname)
}

US_CODES = {
    "1", "7", "51", "52", "53", "54", "55", "56", "57", "58",
    "501", "502", "503", "504", "505", "506", "507", "509", "591",
    "592", "593", "594", "595", "596", "597", "598", "599",
}
INDIA_CODES = {"91"}
CHINA_CODES = {"86"}
ASIA_PACIFIC_CODES = {
    "60", "61", "62", "63", "64", "65", "66", "81", "82", "84",
    "852", "853", "855", "856", "880", "886", "960", "961", "962",
    "963", "964", "965", "966", "967", "968", "970", "971", "972",
    "973", "974", "975", "976", "977", "992", "993", "994", "995",
    "996", "998",
}


def endpoint_for_region(region: str) -> str:
    """Return Tuya's mobile API endpoint for a named account region."""
    try:
        return REGION_ENDPOINTS[region]
    except KeyError as err:
        raise ValueError(f"Unsupported Tuya region: {region!r}") from err


def endpoint_for_api_host(api_host: str) -> str | None:
    """Return the canonical endpoint for a known Tuya mobile API host."""
    return _HOST_ENDPOINTS.get(api_host.strip().lower())


def endpoint_for_country_code(country_code: str) -> str:
    """Return Tuya's mobile API endpoint for an international calling code."""
    code = country_code.strip().lstrip("+")
    if code in US_CODES:
        return REGION_ENDPOINTS["americas"]
    if code in INDIA_CODES:
        return REGION_ENDPOINTS["india"]
    if code in CHINA_CODES:
        return REGION_ENDPOINTS["china"]
    if code in ASIA_PACIFIC_CODES:
        return REGION_ENDPOINTS["asia_pacific"]
    return REGION_ENDPOINTS["europe"]
