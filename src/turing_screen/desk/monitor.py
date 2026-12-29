"""Read-only Home Assistant multi-room monitor snapshot builder and cache."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Callable

import httpx

from ..renderer.config import DeskConsoleConfig, HaApiConfig

_LOGGER = logging.getLogger(__name__)

_CAMERA_ENTITY_RE = re.compile(r"^camera\.[a-z0-9_]+$")

_DEFAULT_IGNORE_LIGHT_TOKENS = (
    "indicator_light",
    "指示灯",
    "backlight",
    "背光",
    "status_light",
)
_DEFAULT_IGNORE_DOOR_TOKENS = (
    "dishwasher",
    "washer",
    "oven",
    "洗碗机",
    "洗衣机",
    "烤箱",
)
_DEFAULT_IGNORE_TEMP_TOKENS = (
    "cpu",
    "gpu",
    "battery",
    "charger",
    "router",
    "热水器",
    "烤箱",
    "净水器",
)

_DEFAULT_ROOM_LABELS = (
    "室内主区",
    "客厅",
    "主卧",
    "卧室",
    "次卧",
    "儿童房",
    "书房",
    "厨房",
    "餐厅",
    "阳台",
    "卫生间",
    "衣帽间",
    "酒柜",
    "弱电箱",
    "干燥箱",
)

_WEATHER_ZH_MAP: dict[str, str] = {
    "sunny": "晴",
    "clear-night": "晴夜",
    "partlycloudy": "多云",
    "cloudy": "阴",
    "rainy": "雨",
    "pouring": "暴雨",
    "snowy": "雪",
    "snowy-rainy": "雨夹雪",
    "fog": "雾",
    "windy": "大风",
    "windy-variant": "大风多云",
    "lightning": "雷电",
    "lightning-rainy": "雷阵雨",
    "hail": "冰雹",
    "exceptional": "异常",
}

DEFAULT_QUICK_QUERIES: list[dict[str, str]] = [
    {
        "label": "室内温度",
        "text": "家里现在各个房间温度分别是多少？只查询，不要操作任何设备。",
    },
    {
        "label": "亮灯情况",
        "text": "现在家里有哪些灯是开着的？只查询，不要操作任何设备。",
    },
    {
        "label": "家居概况",
        "text": "简短汇报一下家里现在的温湿度和设备状态，只查询不要操作设备。",
    },
]

_COMMON_ROOM_MATCHERS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("living_room", "livingroom", "客厅"), "客厅"),
    (("master_bedroom", "主卧"), "主卧"),
    (("kids_room", "child_room", "儿童房"), "儿童房"),
    (("study", "office", "书房"), "书房"),
    (("bedroom", "卧室"), "卧室"),
    (("kitchen", "厨房"), "厨房"),
    (("dining", "餐厅"), "餐厅"),
    (("balcony", "阳台"), "阳台"),
    (("bathroom", "卫生间"), "卫生间"),
    (("cloakroom", "衣帽间"), "衣帽间"),
    (("酒柜上层",), "酒柜上层"),
    (("酒柜底层",), "酒柜底层"),
    (("酒柜",), "酒柜"),
    (("干燥箱",), "干燥箱"),
    (("弱电箱",), "弱电箱"),
)


def _clean_short_name(raw: str, strip_suffixes: tuple[str, ...]) -> str:
    name = re.sub(r"\s+", " ", (raw or "")).strip()
    for suf in strip_suffixes:
        if name.endswith(suf) and len(name) > len(suf):
            name = name[: -len(suf)].strip()
    return name


def _format_num(val: float, unit: str) -> str:
    if abs(val - round(val)) < 0.05:
        return f"{int(round(val))}{unit}"
    return f"{val:.1f}{unit}"


def _classify_room_label(eid: str, friendly_name: str) -> str:
    text = f"{eid} {friendly_name}".lower()
    for needles, label in _COMMON_ROOM_MATCHERS:
        if any(needle in text for needle in needles):
            return label
    cleaned = _clean_short_name(
        friendly_name,
        ("相对湿度", "温湿度传感器", "温湿度计", "湿度", "温度"),
    )
    if cleaned:
        return cleaned[:10]
    fallback = _clean_short_name(friendly_name, ())
    return fallback[:10] if fallback else eid


def _pair_env_prefix(eid: str) -> str:
    base = eid.split(".", 1)[-1]
    base = re.sub(r"_(relative_humidity|temperature|humidity)(_p_\d+_\d+)?$", "", base)
    base = re.sub(r"_env$", "", base)
    return base


def _sniff_image_mime(data: bytes, header_ctype: str = "") -> str:
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    clean_hdr = (header_ctype or "").split(";", 1)[0].strip().lower()
    if clean_hdr.startswith("image/"):
        return clean_hdr
    return "image/jpeg"


def _scrub_secret(msg: str, secret: str) -> str:
    if secret and secret in msg:
        return msg.replace(secret, "<REDACTED>")
    return msg


def _merge_tokens(defaults: tuple[str, ...], extra: list[str] | None) -> tuple[str, ...]:
    items = [tok.lower() for tok in defaults if tok]
    if extra:
        for tok in extra:
            clean = str(tok).strip().lower()
            if clean and clean not in items:
                items.append(clean)
    return tuple(items)


def build_ha_monitor_snapshot(
    states: list[dict[str, Any]],
    cfg: DeskConsoleConfig | None = None,
) -> dict[str, Any]:
    """Build a read-only multi-room monitor snapshot from raw HA `/api/states`."""
    ignore_light = _merge_tokens(
        _DEFAULT_IGNORE_LIGHT_TOKENS,
        cfg.ignore_light_tokens if cfg is not None else None,
    )
    ignore_door = _merge_tokens(
        _DEFAULT_IGNORE_DOOR_TOKENS,
        cfg.ignore_door_tokens if cfg is not None else None,
    )
    ignore_temp = _merge_tokens(
        _DEFAULT_IGNORE_TEMP_TOKENS,
        cfg.ignore_temp_tokens if cfg is not None else None,
    )
    traffic_eid = (cfg.traffic_entity_id if cfg is not None else "").strip()
    custom_priority = [r.strip() for r in (cfg.room_priority if cfg is not None else []) if r.strip()]

    weather_text = ""
    lights_on = 0
    lights_total = 0
    light_on_names: list[str] = []
    doors_total = 0
    door_open_names: list[str] = []
    occupancy: list[dict[str, Any]] = []
    covers: list[dict[str, str]] = []
    climate_info: dict[str, str] | None = None
    cameras: list[dict[str, str]] = []
    playing_media: list[dict[str, str]] = []
    traffic_val = ""

    env_by_prefix: dict[str, dict[str, Any]] = {}
    env_by_label: dict[str, dict[str, Any]] = {}
    wine_sub: dict[str, str] = {}

    for item in states:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("entity_id") or "")
        st = str(item.get("state") or "")
        attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        fn = str(attrs.get("friendly_name") or eid)
        dc = str(attrs.get("device_class") or "").lower()
        low_all = f"{eid} {fn}".lower()

        if eid.startswith("weather.") and not weather_text and st not in ("unknown", "unavailable"):
            cond = _WEATHER_ZH_MAP.get(st.lower(), st)
            temp = attrs.get("temperature")
            if isinstance(temp, (int, float)):
                weather_text = f"{cond} {int(round(float(temp)))}°C"
            else:
                weather_text = cond
            continue

        if eid.startswith("light.") and st not in ("unavailable", "unknown"):
            if any(tok in low_all for tok in ignore_light):
                continue
            lights_total += 1
            if st == "on":
                lights_on += 1
                clean_l = _clean_short_name(fn, ("灯",))
                if clean_l and clean_l not in light_on_names:
                    light_on_names.append(clean_l)
            continue

        if eid.startswith("binary_sensor.") and st not in ("unavailable", "unknown"):
            if (dc in ("door", "window", "opening") or "门窗" in fn) and not any(
                tok in low_all for tok in ignore_door
            ):
                doors_total += 1
                if st == "on":
                    dname = _clean_short_name(fn, ("门窗传感器", "接触状态"))
                    door_open_names.append(dname[:10] if dname else "门窗")
            elif dc in ("occupancy", "presence") or "有人" in fn:
                olabel = _classify_room_label(eid, fn)
                if olabel == eid:
                    olabel = (
                        _clean_short_name(fn, ("有人无人状态", "有人无人", "存在传感器", "标准", "传感器"))[:6]
                        or "人在"
                    )
                if not any(x["label"] == olabel for x in occupancy):
                    occupancy.append({"label": olabel[:6], "present": st == "on"})
            continue

        if eid.startswith("cover.") and st not in ("unavailable", "unknown"):
            if "airer" in low_all or "晾衣架" in fn:
                continue
            clabel = _clean_short_name(fn, ("窗帘",))
            if not clabel:
                clabel = "窗帘"
            covers.append({"label": clabel[:6], "state": st})
            continue

        if eid.startswith("climate.") and climate_info is None and st not in ("unavailable", "unknown"):
            ctemp = attrs.get("current_temperature")
            climate_info = {
                "label": _clean_short_name(fn, ())[:6] or "空调",
                "state": st,
                "temp": f"{int(round(float(ctemp)))}°C" if isinstance(ctemp, (int, float)) else "",
            }
            continue

        if eid.startswith("camera.") and st not in ("unavailable",):
            cameras.append({"entity_id": eid, "name": _clean_short_name(fn, ())[:14] or eid, "state": st})
            continue

        if eid.startswith("media_player.") and st == "playing":
            playing_media.append(
                {
                    "name": _clean_short_name(fn, ("音箱",))[:10] or "媒体",
                    "title": str(attrs.get("media_title") or "")[:24],
                }
            )
            continue

        if traffic_eid and eid == traffic_eid and st not in ("unknown", "unavailable"):
            unit = str(attrs.get("unit_of_measurement") or "")
            traffic_val = f"{st}{unit}"
            continue

        if eid.startswith("sensor.") and dc in ("temperature", "humidity") and st not in ("unknown", "unavailable"):
            if any(tok in low_all for tok in ignore_temp):
                continue
            try:
                num = float(st)
            except ValueError:
                continue
            label = _classify_room_label(eid, fn)
            if label in ("酒柜上层", "酒柜底层") and dc == "temperature":
                short_key = "上" if "上层" in label else "底"
                wine_sub[short_key] = _format_num(num, "°")
                continue
            prefix = _pair_env_prefix(eid)
            entry = env_by_prefix.get(prefix)
            if entry is None:
                entry = {"label": label, "temp": None, "hum": None, "sub": ""}
                env_by_prefix[prefix] = entry
            elif entry["label"] == prefix and label != eid:
                entry["label"] = label
            if dc == "temperature":
                entry["temp"] = num
            else:
                entry["hum"] = num

    for entry in env_by_prefix.values():
        lbl = str(entry["label"])
        existing = env_by_label.get(lbl)
        if existing is None:
            env_by_label[lbl] = entry
        else:
            if existing["temp"] is None and entry["temp"] is not None:
                existing["temp"] = entry["temp"]
            if existing["hum"] is None and entry["hum"] is not None:
                existing["hum"] = entry["hum"]

    if "酒柜" in env_by_label and wine_sub:
        parts = [f"{k}{wine_sub[k]}" for k in ("上", "底") if k in wine_sub]
        env_by_label["酒柜"]["sub"] = " / ".join(parts)

    occ_map = {o["label"]: bool(o["present"]) for o in occupancy}
    ordered_labels: list[str] = []
    for preferred in custom_priority:
        if preferred in env_by_label and preferred not in ordered_labels:
            ordered_labels.append(preferred)
    for preferred in _DEFAULT_ROOM_LABELS:
        if preferred in env_by_label and preferred not in ordered_labels:
            ordered_labels.append(preferred)
    for lbl in env_by_label:
        if lbl not in ordered_labels:
            ordered_labels.append(lbl)

    rooms: list[dict[str, str]] = []
    for lbl in ordered_labels[:6]:
        entry = env_by_label[lbl]
        t_str = _format_num(entry["temp"], "°C") if entry["temp"] is not None else "--"
        h_str = f"{int(round(entry['hum']))}%" if entry["hum"] is not None else ""
        sub_parts: list[str] = []
        if entry.get("sub"):
            sub_parts.append(str(entry["sub"]))
        if lbl in occ_map:
            sub_parts.append("有人" if occ_map[lbl] else "无人")
        rooms.append(
            {
                "label": lbl,
                "temp": t_str,
                "hum": h_str,
                "sub": " · ".join(sub_parts),
            }
        )

    occupancy.sort(key=lambda x: (0 if x["present"] else 1, x["label"]))
    return {
        "updated_at": time.strftime("%H:%M:%S"),
        "weather": weather_text,
        "lights": {"on": lights_on, "total": lights_total, "names": light_on_names[:8]},
        "doors": {"open_count": len(door_open_names), "total": doors_total, "open_names": door_open_names[:4]},
        "occupancy": occupancy[:4],
        "covers": covers[:3],
        "climate": climate_info,
        "rooms": rooms,
        "traffic": traffic_val,
        "cameras": cameras[:2],
        "playing_media": playing_media[:2],
    }


class DeskMonitorCache:
    """Thread-safe TTL cache for HA room monitor data and safe camera snapshot proxy."""

    def __init__(
        self,
        ha_cfg: HaApiConfig,
        desk_cfg: DeskConsoleConfig,
        *,
        fetch_states_fn: Callable[[], list[dict[str, Any]]] | None = None,
        fetch_camera_fn: Callable[[str], bytes] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.ha_cfg = ha_cfg
        self.desk_cfg = desk_cfg
        self._fetch_states_fn = fetch_states_fn
        self._fetch_camera_fn = fetch_camera_fn
        self._logger = logger or _LOGGER
        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()
        self._seq = 0
        self._last_ts = 0.0
        self._payload: dict[str, Any] = {
            "seq": 0,
            "ok": False,
            "updated_at": "",
            "weather": "",
            "lights": {"on": 0, "total": 0, "names": []},
            "doors": {"open_count": 0, "total": 0, "open_names": []},
            "occupancy": [],
            "covers": [],
            "climate": None,
            "rooms": [],
            "traffic": "",
            "cameras": [],
            "playing_media": [],
            "error": "",
        }

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(
                    base_url=self.ha_cfg.url.rstrip("/"),
                    timeout=6.0,
                    trust_env=False,
                    limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
                )
            return self._client

    def close(self) -> None:
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    def _is_ha_configured(self) -> bool:
        return bool(self.ha_cfg.enabled and self.ha_cfg.url and self.ha_cfg.token)

    def _fetch_states_default(self) -> list[dict[str, Any]]:
        client = self._get_client()
        resp = client.get(
            "/api/states",
            headers={"Authorization": f"Bearer {self.ha_cfg.token}"},
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def get_snapshot(self, *, force: bool = False) -> dict[str, Any]:
        ttl = max(2.0, float(self.desk_cfg.monitor_ttl_sec))
        now = time.time()
        with self._lock:
            if not force and self._last_ts > 0 and (now - self._last_ts) < ttl:
                return dict(self._payload)

        if self._fetch_states_fn is None and not self._is_ha_configured():
            return self._set_error("HA 未配置")

        try:
            states = self._fetch_states_fn() if self._fetch_states_fn is not None else self._fetch_states_default()
            data = build_ha_monitor_snapshot(states, self.desk_cfg)
            data["ok"] = True
            data["error"] = ""
            cmp_next = {k: v for k, v in data.items() if k != "updated_at"}
            with self._lock:
                cmp_prev = {k: v for k, v in self._payload.items() if k not in ("seq", "updated_at")}
                if cmp_next != cmp_prev or self._seq == 0:
                    self._seq += 1
                data["seq"] = self._seq
                self._payload = data
                self._last_ts = time.time()
                return dict(self._payload)
        except Exception as exc:
            msg = _scrub_secret(str(exc), self.ha_cfg.token)
            self._logger.warning("Desk HA monitor fetch failed: %s", msg)
            return self._set_error(msg)

    def _set_error(self, msg: str) -> dict[str, Any]:
        clean = _scrub_secret(msg, self.ha_cfg.token)
        with self._lock:
            if clean != self._payload.get("error"):
                self._seq += 1
            next_p = dict(self._payload)
            next_p["ok"] = False
            next_p["error"] = clean
            next_p["seq"] = self._seq
            self._payload = next_p
            self._last_ts = time.time()
            return dict(self._payload)

    def _json_error(self, status: int, message: str) -> tuple[int, str, bytes]:
        return (
            status,
            "application/json; charset=utf-8",
            json.dumps({"ok": False, "error": _scrub_secret(message, self.ha_cfg.token)}, ensure_ascii=False).encode("utf-8"),
        )

    def fetch_camera_snapshot(
        self,
        entity_id: str,
        *,
        max_bytes: int = 1024 * 1024,
    ) -> tuple[int, str, bytes]:
        clean = (entity_id or "").strip()
        if not _CAMERA_ENTITY_RE.fullmatch(clean):
            return self._json_error(400, "Invalid camera entity_id")

        if self._fetch_camera_fn is None and not self._is_ha_configured():
            return self._json_error(503, "Camera proxy unavailable (HA not configured)")

        header_ctype = ""
        try:
            if self._fetch_camera_fn is not None:
                data = self._fetch_camera_fn(clean)
            else:
                client = self._get_client()
                with client.stream(
                    "GET",
                    f"/api/camera_proxy/{clean}",
                    headers={"Authorization": f"Bearer {self.ha_cfg.token}"},
                    timeout=8.0,
                ) as resp:
                    if resp.status_code >= 400:
                        return self._json_error(int(resp.status_code), f"Camera HTTP {resp.status_code}")
                    header_ctype = resp.headers.get("content-type", "")
                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            return self._json_error(502, "Camera snapshot exceeds 1 MiB")
                    data = bytes(buf)
        except httpx.HTTPStatusError as exc:
            return self._json_error(int(exc.response.status_code), f"Camera HTTP {exc.response.status_code}")
        except Exception as exc:
            return self._json_error(502, f"Camera fetch failed: {exc}")

        if not data:
            return self._json_error(502, "Empty camera frame")
        if len(data) > max_bytes:
            return self._json_error(502, "Camera snapshot exceeds 1 MiB")
        return 200, _sniff_image_mime(data, header_ctype), data
