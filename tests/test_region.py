import pytest

from custom_components.tuya_camera.region import (
    REGION_ENDPOINTS,
    endpoint_for_api_host,
    endpoint_for_country_code,
    endpoint_for_region,
)


def test_brazil_routes_to_american_data_center():
    assert endpoint_for_country_code("+55") == "https://a1.tuyaus.com/api.json"


def test_india_china_and_singapore_have_dedicated_routes():
    assert endpoint_for_country_code("91").endswith("tuyain.com/api.json")
    assert endpoint_for_country_code("86").endswith("tuyacn.com/api.json")
    assert endpoint_for_country_code("65").endswith("iotbing.com/api.json")


def test_europe_is_the_safe_default():
    assert endpoint_for_country_code("39") == "https://a1.tuyaeu.com/api.json"


def test_named_regions_resolve_to_expected_endpoints():
    for region, expected in REGION_ENDPOINTS.items():
        assert endpoint_for_region(region) == expected
    with pytest.raises(ValueError, match="Unsupported Tuya region"):
        endpoint_for_region("mars")


def test_api_host_lookup_accepts_only_known_tuya_hosts():
    assert endpoint_for_api_host(" A1.TUYAUS.COM ") == "https://a1.tuyaus.com/api.json"
    assert endpoint_for_api_host("a1-sg.iotbing.com") == "https://a1-sg.iotbing.com/api.json"
    assert endpoint_for_api_host("evil.example.invalid") is None
    assert endpoint_for_api_host("") is None
