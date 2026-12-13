"""Tests for Home Assistant REST API state extraction and polling collector."""

from __future__ import annotations

from unittest.mock import MagicMock, patch
import pytest

from turing_screen.collectors.ha_rest import HaRestCollector, extract_ha_value
from turing_screen.renderer.config import HaApiConfig, HaEntityBinding


def test_extract_ha_value_variants():
    # Direct attribute + decimals
    pc1_state = {"state": "20.0", "attributes": {"cpu": 20.0, "gpu": 0.18, "memory": 33.85}}
    assert extract_ha_value(pc1_state, HaEntityBinding(key="pc1_gpu", entity_id="sensor.pc1_status", attribute="gpu", decimals=0)) == "0"
    assert extract_ha_value(pc1_state, HaEntityBinding(key="pc1_mem", entity_id="sensor.pc1_status", attribute="memory", decimals=0)) == "34"

    # List index in nested attribute
    rasp_state = {"state": "OK", "attributes": {"DISKinfo": ["57.1G", "18.5G", "36.0G", "34%"], "CPUtemp": 47.7}}
    assert extract_ha_value(rasp_state, HaEntityBinding(key="pi_disk", entity_id="sensor.raspinfo", attribute="DISKinfo.3")) == "34%"
    assert extract_ha_value(rasp_state, HaEntityBinding(key="pi_temp", entity_id="sensor.raspinfo", attribute="CPUtemp", decimals=1)) == "47.7"

    # Scale MiB -> GiB
    gcp_state = {"state": "24985.6", "attributes": {"remaining_quota_gb": 502.8}}
    assert extract_ha_value(gcp_state, HaEntityBinding(key="gcp_used", entity_id="sensor.gcp_traffic", scale=1 / 1024, decimals=1)) == "24.4"

    # Weather translation & unavailable fallback
    weather_state = {"state": "rainy", "attributes": {"temperature": 10.7}}
    assert extract_ha_value(weather_state, HaEntityBinding(key="w", entity_id="weather.home", translate_weather=True)) == "雨"
    unavail = {"state": "unavailable", "attributes": {}}
    assert extract_ha_value(unavail, HaEntityBinding(key="washer", entity_id="sensor.washer", fallback="待机")) == "待机"


def test_ha_rest_collector_fetch_all():
    cfg = HaApiConfig(
        enabled=True,
        url="http://192.168.31.5:8123",
        token="dummy-token",
        entities=[
            HaEntityBinding(key="weather_desc", entity_id="weather.home", translate_weather=True),
            HaEntityBinding(key="pi_temp", entity_id="sensor.raspinfo", attribute="CPUtemp", decimals=1),
        ],
    )
    mock_resp = MagicMock()
    mock_resp.json.return_value = [
        {"entity_id": "weather.home", "state": "cloudy", "attributes": {}},
        {"entity_id": "sensor.raspinfo", "state": "OK", "attributes": {"CPUtemp": 46.2}},
    ]
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.return_value = mock_resp

    with patch("turing_screen.collectors.ha_rest.httpx.Client", return_value=mock_client):
        result = HaRestCollector(cfg).fetch_all()

    assert result == {"weather_desc": "阴", "pi_temp": "46.2"}


def test_ha_rest_collector_fetch_history_and_state():
    cfg = HaApiConfig(enabled=True, url="http://192.168.31.5:8123", token="dummy-token")
    hist_resp = MagicMock()
    hist_resp.json.return_value = [
        [
            {"entity_id": "sensor.rack_t", "state": "20.5", "last_changed": "2026-12-13T01:00:00Z"},
            {"entity_id": "sensor.rack_t", "state": "unavailable", "last_changed": "2026-12-13T02:00:00Z"},
            {"entity_id": "sensor.rack_t", "state": "20.1", "last_changed": "2026-12-13T00:30:00+00:00"},
        ],
        [
            {"entity_id": "sensor.rack_h", "state": "55", "last_updated": "2026-12-13T01:30:00Z"},
        ],
    ]
    state_resp = MagicMock()
    state_resp.json.return_value = {"entity_id": "switch.rack_fan", "state": "off"}

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.side_effect = [hist_resp, state_resp]

    with patch("turing_screen.collectors.ha_rest.httpx.Client", return_value=mock_client):
        collector = HaRestCollector(cfg)
        hist = collector.fetch_history(["sensor.rack_t", "sensor.rack_h"], hours=24.0)
        fan = collector.fetch_entity_state("switch.rack_fan")

    assert len(hist["sensor.rack_t"]) == 2
    assert hist["sensor.rack_t"][0][1] == 20.1
    assert hist["sensor.rack_t"][1][1] == 20.5
    assert hist["sensor.rack_h"][0][1] == 55.0
    assert fan == "off"


def test_ha_rest_collector_fetch_camera_snapshot():
    cfg = HaApiConfig(enabled=True, url="http://192.168.31.5:8123", token="dummy-token")
    ok_resp = MagicMock()
    ok_resp.content = b"\xff\xd8\xff\xe0dummyjpeg\xff\xd9"
    ok_resp.headers = {"content-type": "image/jpeg"}

    bad_resp = MagicMock()
    bad_resp.content = b"not an image"
    bad_resp.headers = {"content-type": "text/plain"}

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.side_effect = [ok_resp, bad_resp]

    with patch("turing_screen.collectors.ha_rest.httpx.Client", return_value=mock_client):
        collector = HaRestCollector(cfg)
        raw = collector.fetch_camera_snapshot("camera.front_door_n1")
        assert raw == ok_resp.content
        with pytest.raises(ValueError):
            collector.fetch_camera_snapshot("camera.front_door_n1")
