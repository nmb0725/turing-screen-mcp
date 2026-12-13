"""Home Assistant REST API state polling collector."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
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


def _parse_iso_timestamp(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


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

    def fetch_history(
        self,
        entity_ids: list[str],
        hours: float = 24.0,
    ) -> dict[str, list[tuple[float, float]]]:
        """Fetch numeric historical time-series from Home Assistant `/api/history/period`."""
        result: dict[str, list[tuple[float, float]]] = {eid: [] for eid in entity_ids}
        if not self.cfg.enabled or not self.cfg.token or not entity_ids:
            return result

        start_iso = (datetime.now(timezone.utc) - timedelta(hours=max(0.5, float(hours)))).isoformat()
        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Content-Type": "application/json",
        }
        params = {
            "filter_entity_id": ",".join(entity_ids),
            "minimal_response": "true",
            "significant_changes_only": "true",
        }
        with httpx.Client(base_url=self.base_url, timeout=max(self.timeout, 10.0)) as client:
            resp = client.get(f"/api/history/period/{start_iso}", headers=headers, params=params)
            resp.raise_for_status()
            payload = resp.json()

        if not isinstance(payload, list):
            return result

        for series in payload:
            if not isinstance(series, list) or not series:
                continue
            eid = str(series[0].get("entity_id", ""))
            if not eid:
                continue
            pts: list[tuple[float, float]] = []
            for pt in series:
                if not isinstance(pt, dict):
                    continue
                raw_state = str(pt.get("state", "")).strip()
                if raw_state.lower() in ("unavailable", "unknown", "none", ""):
                    continue
                try:
                    val = float(raw_state)
                except ValueError:
                    continue
                if not math.isfinite(val):
                    continue
                ts = _parse_iso_timestamp(pt.get("last_changed") or pt.get("last_updated"))
                if ts is not None:
                    pts.append((ts, val))
            pts.sort(key=lambda item: item[0])
            result[eid] = pts
        return result

    def fetch_entity_state(self, entity_id: str) -> str | None:
        """Best-effort fetch of a single entity's raw state string."""
        if not self.cfg.enabled or not self.cfg.token or not entity_id:
            return None
        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Content-Type": "application/json",
        }
        try:
            with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
                resp = client.get(f"/api/states/{entity_id}", headers=headers)
                resp.raise_for_status()
                data = resp.json()
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        text = str(data.get("state", "")).strip()
        if text.lower() in ("unavailable", "unknown", "none", ""):
            return None
        return text

    def fetch_camera_snapshot(self, entity_id: str, timeout: float = 12.0) -> bytes:
        """Fetch latest camera snapshot bytes from Home Assistant `/api/camera_proxy`."""
        if not self.cfg.enabled or not self.cfg.token:
            raise RuntimeError("Home Assistant REST API 未启用")
        eid = entity_id.strip()
        if not eid:
            raise ValueError("entity_id is required")

        headers = {"Authorization": f"Bearer {self.cfg.token}"}
        with httpx.Client(base_url=self.base_url, timeout=max(self.timeout, float(timeout))) as client:
            resp = client.get(f"/api/camera_proxy/{eid}", headers=headers)
            resp.raise_for_status()

        raw = resp.content
        ctype = resp.headers.get("content-type", "").lower()
        is_image = ctype.startswith("image/") or raw.startswith((b"\xff\xd8", b"\x89PNG"))
        if not raw or not is_image:
            raise ValueError("Invalid camera snapshot response")
        return raw
