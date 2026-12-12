"""Home Assistant REST API state polling collector."""

from __future__ import annotations

from typing import Any

import httpx

from ..renderer.config import HaApiConfig, HaEntityBinding

_WEATHER_ZH: dict[str, str] = {
    "sunny": "晴",
    "clear-night": "晴夜",
    "partlycloudy": "多云",
    "cloudy": "阴",
    "rainy": "雨",
    "pouring": "大雨",
    "lightning-rainy": "雷阵雨",
    "snowy": "雪",
    "snowy-rainy": "雨夹雪",
    "fog": "雾",
    "windy": "大风",
    "windy-variant": "大风",
    "hail": "冰雹",
    "exceptional": "异常",
}


def _resolve_attribute(attrs: Any, path: str) -> Any:
    cur = attrs
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def extract_ha_value(entity_state: dict[str, Any] | None, binding: HaEntityBinding) -> str:
    """Extract and format a single Home Assistant entity state or nested attribute."""
    if entity_state is None:
        return binding.fallback

    if binding.attribute:
        raw = _resolve_attribute(entity_state.get("attributes", {}), binding.attribute)
    else:
        raw = entity_state.get("state")

    if raw is None:
        return binding.fallback

    text = str(raw).strip()
    if text.lower() in ("unavailable", "unknown", "none", ""):
        return binding.fallback

    if binding.translate_weather:
        return _WEATHER_ZH.get(text.lower(), text)

    if binding.scale is not None or binding.decimals is not None:
        try:
            num = float(text)
            if binding.scale is not None:
                num *= binding.scale
            if binding.decimals is not None:
                if binding.decimals <= 0:
                    return str(int(round(num)))
                return f"{num:.{binding.decimals}f}"
            return str(num)
        except ValueError:
            return text

    return text


class HaRestCollector:
    """Polls Home Assistant `/api/states` using a Long-Lived Access Token."""

    def __init__(self, cfg: HaApiConfig, timeout: float = 6.0) -> None:
        self.cfg = cfg
        self.base_url = cfg.url.rstrip("/")
        self.timeout = timeout

    def fetch_all(self) -> dict[str, str]:
        """Fetch all configured entity bindings in a single `/api/states` request."""
        if not self.cfg.enabled or not self.cfg.token or not self.cfg.entities:
            return {}

        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Content-Type": "application/json",
        }
        with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
            resp = client.get("/api/states", headers=headers)
            resp.raise_for_status()
            states_list = resp.json()

        by_id: dict[str, dict[str, Any]] = {}
        if isinstance(states_list, list):
            for item in states_list:
                if isinstance(item, dict) and item.get("entity_id"):
                    by_id[str(item["entity_id"])] = item

        results: dict[str, str] = {}
        for binding in self.cfg.entities:
            results[binding.key] = extract_ha_value(by_id.get(binding.entity_id), binding)
        return results
