"""Home Assistant REST API state polling collector."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import ipaddress
import math
import re
import threading
from typing import Any
import urllib.parse

import httpx

from ..renderer.config import HaApiConfig, HaEntityBinding
from ..state import HomeEvent, WeatherForecastDay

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


_FORECAST_WEATHER_ZH: dict[str, str] = {
    **_WEATHER_ZH,
    "rainy": "小雨",
}

_ZH_NAME_SUFFIXES: tuple[str, ...] = (
    "温湿度传感器",
    "相对湿度",
    "剩余时间",
    "电源开关",
    "开关",
    "电源",
    "温度",
    "湿度",
    "功耗",
    "功率",
    "电量",
    "状态",
)
_EN_NAME_SUFFIX_RE = re.compile(r"\s+(?:switch|temperature|humidity|power|status)$", re.IGNORECASE)


def clean_ha_friendly_name(raw_name: str | None) -> str:
    """Normalize HA `friendly_name` by stripping Xiaomi/integration service & attribute suffixes."""
    text = str(raw_name or "").strip()
    if not text:
        return ""

    parts = re.split(r"\s{2,}", text, maxsplit=1)
    candidate = parts[0].strip() or text

    while True:
        trimmed = candidate
        for suffix in _ZH_NAME_SUFFIXES:
            sep_suffix = f" {suffix}"
            if trimmed.endswith(sep_suffix) and len(trimmed) > len(sep_suffix):
                trimmed = trimmed[: -len(sep_suffix)].strip()
                break
        if trimmed == candidate:
            m = _EN_NAME_SUFFIX_RE.search(trimmed)
            if m and m.start() > 0:
                trimmed = trimmed[: m.start()].strip()
        if trimmed == candidate or not trimmed:
            break
        candidate = trimmed

    return candidate or text


def extract_ha_friendly_name(entity_state: dict[str, Any] | None) -> str:
    """Extract and clean `attributes.friendly_name` from a Home Assistant state object."""
    if not isinstance(entity_state, dict):
        return ""
    attrs = entity_state.get("attributes")
    if not isinstance(attrs, dict):
        return ""
    return clean_ha_friendly_name(attrs.get("friendly_name"))


def format_ha_state_event(
    entity_id: str,
    label: str,
    state: str,
    prev_state: str | None = None,
) -> tuple[str, str, str] | None:
    """Format a Home Assistant entity state transition into (title, detail, level)."""
    eid = entity_id.strip().lower()
    raw = str(state or "").strip()
    low = raw.lower()
    prev_low = str(prev_state or "").strip().lower()
    is_washer = "left_time" in eid or "washer" in eid
    idle_tokens = ("", "unknown", "unavailable", "none", "0", "0:00", "待机")

    if is_washer:
        if prev_state is not None and prev_low not in idle_tokens and low in idle_tokens:
            return (f"{label} · 洗涤已完成", "已结束运行", "ok")
        if low not in idle_tokens:
            return (f"{label} · 运行中", f"剩余 {raw}", "info")
        return None

    if low in ("", "unknown", "unavailable", "none"):
        return None

    if eid.startswith("event.") and "motion" in eid:
        return (f"{label} · 检测到移动", "画面变动记录", "warn")

    if eid.startswith("switch."):
        if low == "on" and prev_low != "on":
            return (f"{label} · 已开启", "设备运行中", "info")
        if low == "off" and prev_low == "on":
            return (f"{label} · 已关闭", "已恢复待机", "muted")
        return None

    return (f"{label} · {raw}", "", "info")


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
        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(
                    base_url=self.base_url,
                    timeout=self.timeout,
                    limits=httpx.Limits(max_connections=6, max_keepalive_connections=3),
                )
            return self._client

    def close(self) -> None:
        """Close the shared persistent HTTP client if opened."""
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def fetch_all_with_states(self) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
        """Fetch configured entity bindings plus raw entity state dicts in one `/api/states` call."""
        if not self.cfg.enabled or not self.cfg.token:
            return {}, {}

        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Content-Type": "application/json",
        }
        client = self._get_client()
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
        return results, by_id

    def fetch_states_list(self) -> list[dict[str, Any]]:
        """Fetch raw entity state dicts list from Home Assistant `/api/states`."""
        if not self.cfg.enabled or not self.cfg.token:
            return []
        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Content-Type": "application/json",
        }
        client = self._get_client()
        resp = client.get("/api/states", headers=headers)
        resp.raise_for_status()
        states_list = resp.json()
        if not isinstance(states_list, list):
            return []
        return [item for item in states_list if isinstance(item, dict)]

    def fetch_all(self) -> dict[str, str]:
        """Fetch all configured entity bindings in a single `/api/states` request."""
        if not self.cfg.enabled or not self.cfg.token or not self.cfg.entities:
            return {}
        results, _ = self.fetch_all_with_states()
        return results

    def fetch_weather_forecast(self, entity_id: str, days: int = 3) -> list[WeatherForecastDay]:
        """Fetch daily weather forecasts via `/api/services/weather/get_forecasts?return_response`."""
        eid = entity_id.strip()
        if not self.cfg.enabled or not self.cfg.token or not eid:
            return []

        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Content-Type": "application/json",
        }
        try:
            client = self._get_client()
            resp = client.post(
                "/api/services/weather/get_forecasts?return_response",
                headers=headers,
                json={"entity_id": eid, "type": "daily"},
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            return []

        if not isinstance(payload, dict):
            return []
        svc = payload.get("service_response", payload)
        if not isinstance(svc, dict):
            return []
        ent_data = svc.get(eid, {})
        if not isinstance(ent_data, dict):
            return []
        raw_list = ent_data.get("forecast", [])
        if not isinstance(raw_list, list):
            return []

        today = datetime.now().date()
        results: list[WeatherForecastDay] = []
        for idx, item in enumerate(raw_list[: max(1, int(days))]):
            if not isinstance(item, dict):
                continue
            label = f"+{idx}天"
            ts = _parse_iso_timestamp(item.get("datetime"))
            if ts is not None:
                local_date = datetime.fromtimestamp(ts).astimezone().date()
                delta_days = (local_date - today).days
                if delta_days == 0:
                    label = "今天"
                elif delta_days == 1:
                    label = "明天"
                elif delta_days == 2:
                    label = "后天"
                else:
                    label = f"{local_date.month}/{local_date.day}"

            cond_raw = str(item.get("condition", "")).strip().lower()
            cond = _FORECAST_WEATHER_ZH.get(cond_raw, cond_raw or "--")

            def _opt_float(key: str) -> float | None:
                val = item.get(key)
                if val is None:
                    return None
                try:
                    num = float(val)
                    return num if math.isfinite(num) else None
                except (TypeError, ValueError):
                    return None

            results.append(
                WeatherForecastDay(
                    label=label,
                    condition=cond,
                    temp_low=_opt_float("templow"),
                    temp_high=_opt_float("temperature"),
                    humidity=_opt_float("humidity"),
                    precipitation=_opt_float("precipitation"),
                )
            )
        return results

    def fetch_recent_events(
        self,
        entity_labels: dict[str, str],
        hours: float = 24.0,
        limit: int = 8,
    ) -> list[HomeEvent]:
        """Fetch recent significant home appliance/camera events from `/api/history/period`."""
        if not self.cfg.enabled or not self.cfg.token or not entity_labels:
            return []

        start_iso = (datetime.now(timezone.utc) - timedelta(hours=max(0.5, float(hours)))).isoformat()
        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Content-Type": "application/json",
        }
        params = {
            "filter_entity_id": ",".join(entity_labels.keys()),
            "minimal_response": "true",
            "significant_changes_only": "true",
        }
        try:
            client = self._get_client()
            resp = client.get(
                f"/api/history/period/{start_iso}",
                headers=headers,
                params=params,
                timeout=max(self.timeout, 10.0),
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            return []

        if not isinstance(payload, list):
            return []

        events: list[HomeEvent] = []
        for series in payload:
            if not isinstance(series, list) or not series:
                continue
            eid = str(series[0].get("entity_id", "")).strip()
            if not eid:
                continue
            label = entity_labels.get(eid, eid)
            prev_state: str | None = None
            for pt in series:
                if not isinstance(pt, dict):
                    continue
                cur_state = str(pt.get("state", "")).strip()
                cur_low = cur_state.lower()
                is_washer = "left_time" in eid.lower() or "washer" in eid.lower()
                if cur_low in ("", "unknown", "unavailable", "none") and not is_washer:
                    continue
                if prev_state == cur_state:
                    continue
                formatted = format_ha_state_event(eid, label, cur_state, prev_state=prev_state)
                prev_state = cur_state
                if formatted is None:
                    continue
                title, detail, level = formatted
                ts = None
                if eid.startswith("event."):
                    ts = _parse_iso_timestamp(cur_state)
                if ts is None:
                    ts = _parse_iso_timestamp(pt.get("last_changed") or pt.get("last_updated"))
                if ts is None:
                    continue
                events.append(
                    HomeEvent(
                        timestamp=ts,
                        title=title,
                        detail=detail,
                        level=level,
                        entity_id=eid,
                    )
                )

        events.sort(key=lambda e: e.timestamp, reverse=True)
        deduped: list[HomeEvent] = []
        seen: set[tuple[str, str]] = set()
        for ev in events:
            sig = (ev.entity_id, ev.title)
            if sig in seen:
                continue
            seen.add(sig)
            deduped.append(ev)
            if len(deduped) >= max(0, int(limit)):
                break
        return deduped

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
        client = self._get_client()
        resp = client.get(
            f"/api/history/period/{start_iso}",
            headers=headers,
            params=params,
            timeout=max(self.timeout, 10.0),
        )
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
            client = self._get_client()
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
        client = self._get_client()
        resp = client.get(
            f"/api/camera_proxy/{eid}",
            headers=headers,
            timeout=max(self.timeout, float(timeout)),
        )
        resp.raise_for_status()

        raw = resp.content
        ctype = resp.headers.get("content-type", "").lower()
        is_image = ctype.startswith("image/") or raw.startswith((b"\xff\xd8", b"\x89PNG"))
        if not raw or not is_image:
            raise ValueError("Invalid camera snapshot response")
        return raw


def _default_port_for_scheme(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def _resolve_and_validate_camera_url(
    image_url: str,
    ha_cfg: HaApiConfig | None,
) -> tuple[str, bool]:
    """Validate and resolve a camera image_url, returning (resolved_url, is_ha_origin)."""
    raw_url = str(image_url or "").strip()
    if not raw_url:
        raise ValueError("image_url is required")

    ha_base = ha_cfg.url.rstrip("/") if ha_cfg is not None and ha_cfg.url else ""
    ha_parsed = urllib.parse.urlparse(ha_base) if ha_base else None
    ha_host = (ha_parsed.hostname or "").lower() if ha_parsed else ""
    ha_scheme = ha_parsed.scheme.lower() if ha_parsed else ""
    ha_port = _default_port_for_scheme(ha_scheme, ha_parsed.port) if ha_parsed and ha_scheme else None

    if raw_url.startswith("/") and not raw_url.startswith("//"):
        if ha_cfg is None or not ha_cfg.enabled or not ha_base:
            raise RuntimeError("Home Assistant REST API 未启用")
        return f"{ha_base}{raw_url}", True

    parsed = urllib.parse.urlparse(raw_url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        raise ValueError("Camera image_url must be a relative path or http(s) URL")

    same_origin = bool(
        ha_host
        and scheme == ha_scheme
        and host == ha_host
        and _default_port_for_scheme(scheme, parsed.port) == ha_port
    )
    if not same_origin:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError(f"Camera image_url host not allowed: {host}") from exc
        if not (ip.is_private and not ip.is_loopback and not ip.is_link_local and not ip.is_multicast):
            raise ValueError(f"Camera image_url host not allowed: {host}")
    return raw_url, same_origin


def fetch_camera_image_url(
    image_url: str,
    *,
    ha_cfg: HaApiConfig | None = None,
    timeout: float = 5.0,
    max_bytes: int = 5 * 1024 * 1024,
) -> bytes:
    """Safely download camera image bytes from a relative HA path or allowed LAN URL."""
    resolved_url, is_ha_origin = _resolve_and_validate_camera_url(image_url, ha_cfg)
    headers: dict[str, str] = {}
    if is_ha_origin and ha_cfg is not None and ha_cfg.token:
        headers["Authorization"] = f"Bearer {ha_cfg.token}"

    with httpx.Client(timeout=float(timeout), follow_redirects=False) as client:
        with client.stream("GET", resolved_url, headers=headers) as resp:
            if 300 <= resp.status_code < 400:
                raise ValueError("Redirects are not allowed for camera image_url")
            resp.raise_for_status()
            buf = bytearray()
            for chunk in resp.iter_bytes():
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError("Camera image exceeds max size")
            raw = bytes(buf)
            ctype = resp.headers.get("content-type", "").lower()

    is_webp = len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    is_image = ctype.startswith("image/") or raw.startswith((b"\xff\xd8", b"\x89PNG")) or is_webp
    if not raw or not is_image:
        raise ValueError("Invalid camera image response")
    return raw
