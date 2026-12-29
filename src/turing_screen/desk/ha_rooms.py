"""Home Assistant room-centric state store, RFC 6455 registry client, and camera cache."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import socket
import ssl
import struct
import threading
import time
from typing import Any, Callable
import urllib.parse

import httpx

from ..renderer.config import DeskConsoleConfig, HaApiConfig

_LOGGER = logging.getLogger(__name__)

_CAMERA_ENTITY_RE = re.compile(r"^camera\.[a-z0-9_]+$")
_CONTROLLABLE_DOMAINS = frozenset({"light", "switch", "cover", "climate", "fan", "input_boolean"})
_CONTROLLABLE_ENTITY_RE = re.compile(r"^(light|switch|cover|climate|fan|input_boolean)\.[a-z0-9_]+$")
_WS_MAX_MESSAGE_BYTES = 16 * 1024 * 1024

_DEFAULT_IGNORE_LIGHT_TOKENS = (
    "indicator_light",
    "指示灯",
    "backlight",
    "背光",
    "status_light",
)

_PLUG_CHIP_TEMP_TOKENS = (
    "开关 温度",
    "设备温度",
    "插座 温度",
    "门外插座 温度",
    "晾衣灯 温度",
    "净水器 温度",
    "烤箱 当前温度",
    "电热毯插座",
    "cpu",
    "gpu",
    "battery",
    "charger",
    "router",
)

_ROOM_ORDER_DEFAULTS = (
    "书房",
    "客厅",
    "餐厅",
    "卧室",
    "儿童房",
    "门前",
    "卫生间",
    "厨房",
    "阳台",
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

_CLIMATE_ZH_MAP: dict[str, str] = {
    "cool": "制冷",
    "heat": "制热",
    "dry": "除湿",
    "fan_only": "送风",
    "auto": "自动",
    "heat_cool": "冷暖",
    "off": "关闭",
}

_MICRO_ENV_KEYS = ("酒柜上层", "酒柜底层", "酒柜", "干燥箱", "弱电箱")

_BATTERY_LOW_THRESHOLD = 30.0
_BATTERY_CRIT_THRESHOLD = 15.0
_CONSUMABLE_LOW_THRESHOLD = 20.0
_CONSUMABLE_CRIT_THRESHOLD = 10.0
_MOBILE_DEVICE_TOKENS = (
    "iphone",
    "ipad",
    "macbook",
    "apple_watch",
    "watch",
    "pixel",
    "galaxy",
    "mobile_app",
)
_LOW_BATTERY_ENUM_STATES = frozenset({
    "low",
    "critical",
    "very_low",
    "empty",
    "低",
    "电量低",
    "极低",
    "不足",
    "亏电",
    "低电量",
})
_NORMAL_FAULT_STATES = frozenset({
    "正常",
    "无故障",
    "无异常",
    "无",
    "no faults",
    "no fault",
    "no_fault",
    "none",
    "null",
    "ok",
    "normal",
    "0",
    "false",
    "off",
})
_CONSUMABLE_TOKENS = (
    "filter_life",
    "滤芯剩余",
    "滤网剩余",
    "耗材剩余",
    "brush_life",
    "边刷剩余",
    "主刷剩余",
    "拖布剩余",
    "尘袋",
)
_MAINT_SUFFIXES = (
    "干电池/纽扣电池 电池电量",
    "电池信息 电池电量",
    "电池 电池电量",
    "电量 电池电量",
    "电池电量",
    "Battery Level",
    "Battery",
    "电池",
    "电量",
    "滤芯剩余寿命",
    "滤芯剩余时间",
    "开关 故障",
    "窗帘 故障",
    "净水器 故障",
    "晾衣架 故障",
    "电热毯 故障",
    "故障",
)


def _clean_maintenance_name(friendly_name: str) -> str:
    text = re.sub(r"\s+", " ", (friendly_name or "")).strip()
    changed = True
    while changed and text:
        changed = False
        for suf in _MAINT_SUFFIXES:
            if text.endswith(" " + suf) and len(text) > len(suf) + 1:
                text = text[: -(len(suf) + 1)].strip()
                changed = True
                break
            if text.endswith(suf) and len(text) > len(suf):
                text = text[: -len(suf)].strip()
                changed = True
                break
    return text[:18] if text else (friendly_name or "")[:18]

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


def _clean_device_label(friendly_name: str, domain: str) -> str:
    text = re.sub(r"\s+", " ", (friendly_name or "")).strip()
    text = re.sub(r"\s*\*\s*(自定义|开关次数)", "", text).strip()
    if "-" in text:
        left, right = text.split("-", 1)
        left_clean = left.strip()
        right_clean = right.strip()
        if left_clean and right_clean.startswith(left_clean.split(" ")[0]):
            text = left_clean
    strip_phrases = (
        "灯光",
        "Light",
        "灯",
        "开关 开关",
        "按键 按键",
        "开关",
        "按键",
        "窗帘",
        "空气净化器",
        "浴霸风暖",
        "电热毯",
        "温湿度传感器",
        "摄像机控制",
        "风扇",
        "空调",
        "音箱",
        "电源",
    )
    for phrase in strip_phrases:
        if text.endswith(" " + phrase) and len(text) > len(phrase) + 1:
            text = text[: -(len(phrase) + 1)].strip()
    if domain == "light" and len(text) > 1 and text.endswith(" 灯"):
        text = text[:-2].strip()
    return text[:14] if text else (friendly_name or "")[:14]


def _classify_device_kind(domain: str, name: str, eid: str) -> str:
    low = f"{name} {eid}".lower()
    if domain == "light":
        return "照明"
    if domain == "cover":
        return "窗帘"
    if domain == "climate":
        return "温控"
    if domain == "fan":
        return "风扇"
    if "浴霸" in name or any(k in name for k in ("取暖", "吹风", "换气")):
        return "风暖"
    if "电热毯" in name or "速热" in name:
        return "暖床"
    if any(k in name for k in ("出门", "关灯", "扫地")):
        return "场景"
    if "风扇" in name:
        return "散热"
    if "插座" in name or "usb" in low:
        return "插座"
    if "电源" in name or "水龙头" in name:
        return "电源"
    return "电器"


def _build_room_quick_queries(
    room_name: str,
    devices: list[dict[str, Any]],
    *,
    has_camera: bool,
    has_temp: bool,
) -> list[str]:
    chips: list[str] = []

    def _add(txt: str) -> None:
        clean = txt.strip()
        if clean and clean not in chips and len(chips) < 3:
            chips.append(clean)

    if has_camera:
        _add("门口拍照看一眼")
    lights = [d for d in devices if d["domain"] == "light"]
    if len(lights) >= 2:
        _add(f"关{room_name}所有灯")
    elif len(lights) == 1:
        action = "关" if lights[0]["on"] else "开"
        _add(f"{action}{room_name}{lights[0]['name']}")
    for dev in devices:
        if dev["domain"] == "light":
            continue
        if dev["domain"] == "cover":
            _add(f"{'关闭' if dev['on'] else '打开'}{room_name}{dev['name']}")
        elif dev["kind"] in ("温控", "暖床", "风暖", "散热") or any(
            k in dev["name"] for k in ("打印机", "热水器", "煲汤")
        ):
            _add(f"{'关' if dev['on'] else '开'}{room_name}{dev['name']}")
        if len(chips) >= 3:
            break
    if has_temp:
        _add(f"{room_name}温湿度")
    if len(chips) < 3:
        _add(f"{room_name}设备状态")
    return chips[:3]


def fetch_ha_ws_registry(
    ha_url: str,
    ha_token: str,
    *,
    timeout: float = 6.0,
) -> dict[str, Any]:
    """Read-only HA WebSocket query with RFC 6455 fragmentation and ping/pong support."""
    clean_url = (ha_url or "").strip().rstrip("/")
    tok = (ha_token or "").strip()
    if not clean_url or not tok:
        return {}
    parsed = urllib.parse.urlparse(clean_url)
    host = parsed.hostname
    if not host:
        return {}
    use_tls = parsed.scheme in ("https", "wss")
    port = parsed.port or (443 if use_tls else 80)
    base_path = parsed.path.rstrip("/")
    ws_path = f"{base_path}/api/websocket"

    raw_sock: socket.socket | None = None
    sock: socket.socket | None = None
    try:
        raw_sock = socket.create_connection((host, port), timeout=timeout)
        raw_sock.settimeout(timeout)
        if use_tls:
            sock = ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_hdr = f"{host}:{port}" if parsed.port else host
        req = (
            f"GET {ws_path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise EOFError("WebSocket handshake closed")
            buf.extend(chunk)
            if len(buf) > 65536:
                raise RuntimeError("WebSocket handshake headers too large")
        sep = buf.index(b"\r\n\r\n")
        hdr = bytes(buf[:sep]).decode("latin1", errors="ignore")
        if " 101 " not in hdr.splitlines()[0]:
            raise RuntimeError("WebSocket upgrade rejected")
        del buf[: sep + 4]

        def _rx(n: int) -> bytes:
            while len(buf) < n:
                chunk = sock.recv(65536)
                if not chunk:
                    raise EOFError("WebSocket stream closed")
                buf.extend(chunk)
            out = bytes(buf[:n])
            del buf[:n]
            return out

        def _send_frame(op: int, data: bytes) -> None:
            mask = os.urandom(4)
            header = bytearray([0x80 | op])
            length = len(data)
            if length < 126:
                header.append(0x80 | length)
            elif length < 65536:
                header.append(0x80 | 126)
                header.extend(struct.pack("!H", length))
            else:
                header.append(0x80 | 127)
                header.extend(struct.pack("!Q", length))
            header.extend(mask)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            sock.sendall(bytes(header) + masked)

        def _send_json(obj: dict[str, Any]) -> None:
            _send_frame(0x1, json.dumps(obj).encode("utf-8"))

        def _recv_json() -> dict[str, Any]:
            frag_op: int | None = None
            frag_buf = bytearray()
            while True:
                b1, b2 = _rx(2)
                fin = bool(b1 & 0x80)
                op = b1 & 0x0F
                masked = bool(b2 & 0x80)
                length = b2 & 0x7F
                if length == 126:
                    length = struct.unpack("!H", _rx(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", _rx(8))[0]
                if length > _WS_MAX_MESSAGE_BYTES:
                    raise RuntimeError("WebSocket frame exceeds size limit")
                mask_key = _rx(4) if masked else b""
                payload = _rx(length)
                if masked:
                    payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

                # Control frames may appear interleaved inside a fragmented message
                if op == 0x9:
                    _send_frame(0xA, payload)
                    continue
                if op == 0xA:
                    continue
                if op == 0x8:
                    raise EOFError("WebSocket closed by HA")

                if op == 0x0:
                    if frag_op is None:
                        raise RuntimeError("Unexpected WebSocket continuation frame")
                    if len(frag_buf) + len(payload) > _WS_MAX_MESSAGE_BYTES:
                        raise RuntimeError("WebSocket fragmented message exceeds size limit")
                    frag_buf.extend(payload)
                    if not fin:
                        continue
                    msg_op = frag_op
                    full_payload = bytes(frag_buf)
                    frag_op = None
                    frag_buf.clear()
                elif not fin:
                    if frag_op is not None:
                        raise RuntimeError("Nested fragmented WebSocket data frame")
                    frag_op = op
                    frag_buf = bytearray(payload)
                    continue
                else:
                    msg_op = op
                    full_payload = payload

                if msg_op == 0x1:
                    parsed_msg = json.loads(full_payload.decode("utf-8"))
                    if isinstance(parsed_msg, dict):
                        return parsed_msg

        def _request(req_id: int, msg_type: str) -> Any:
            _send_json({"id": req_id, "type": msg_type})
            while True:
                msg = _recv_json()
                if msg.get("id") == req_id:
                    return msg.get("result") if msg.get("success") else None

        _recv_json()  # auth_required
        _send_json({"type": "auth", "access_token": tok})
        auth_resp = _recv_json()
        if auth_resp.get("type") != "auth_ok":
            raise RuntimeError("HA WebSocket auth failed")

        areas_raw = _request(1, "config/area_registry/list") or []
        devices_raw = _request(2, "config/device_registry/list") or []
        entities_raw = _request(3, "config/entity_registry/list") or []
        exposed_raw = _request(4, "homeassistant/expose_entity/list") or {}

        areas_order: list[dict[str, str]] = []
        area_names: dict[str, str] = {}
        for area in areas_raw:
            if not isinstance(area, dict):
                continue
            aid = str(area.get("area_id") or "").strip()
            aname = str(area.get("name") or aid).strip()
            if aid:
                area_names[aid] = aname
                areas_order.append({"area_id": aid, "name": aname})

        device_areas: dict[str, str] = {}
        for dev in devices_raw:
            if not isinstance(dev, dict):
                continue
            did = str(dev.get("id") or "").strip()
            daid = str(dev.get("area_id") or "").strip()
            if did and daid:
                device_areas[did] = daid

        entity_to_area: dict[str, tuple[str, str]] = {}
        hidden_or_disabled: set[str] = set()
        for ent in entities_raw:
            if not isinstance(ent, dict):
                continue
            eid = str(ent.get("entity_id") or "").strip()
            if not eid:
                continue
            if ent.get("disabled_by") or ent.get("hidden_by"):
                hidden_or_disabled.add(eid)
            aid = str(ent.get("area_id") or "").strip()
            if not aid:
                did = str(ent.get("device_id") or "").strip()
                aid = device_areas.get(did, "")
            if aid and aid in area_names:
                entity_to_area[eid] = (aid, area_names[aid])

        exposed_map = exposed_raw.get("exposed_entities") if isinstance(exposed_raw, dict) else {}
        exposed_ids: set[str] = set()
        if isinstance(exposed_map, dict):
            for eid, cfg_e in exposed_map.items():
                if isinstance(cfg_e, dict) and cfg_e.get("conversation"):
                    exposed_ids.add(str(eid))

        return {
            "areas": areas_order,
            "entity_to_area": entity_to_area,
            "exposed_ids": exposed_ids,
            "hidden_or_disabled_ids": hidden_or_disabled,
        }
    except Exception as exc:
        _LOGGER.warning("HA WebSocket registry fetch failed: %s", _scrub_secret(str(exc), tok))
        return {}
    finally:
        for handle in (sock, raw_sock):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass


def build_ha_rooms_snapshot(
    states: list[dict[str, Any]],
    registry: dict[str, Any] | None = None,
    cfg: DeskConsoleConfig | None = None,
) -> dict[str, Any]:
    """Build a room-centric HA snapshot driven by real Areas, voice-exposed devices, and camera health."""
    reg = registry or {}
    entity_to_area: dict[str, tuple[str, str]] = dict(reg.get("entity_to_area") or {})
    exposed_ids: set[str] = set(reg.get("exposed_ids") or ())
    hidden_ids: set[str] = set(reg.get("hidden_or_disabled_ids") or ())
    use_exposed_filter = bool(exposed_ids)

    ignore_light = _merge_tokens(
        _DEFAULT_IGNORE_LIGHT_TOKENS,
        cfg.ignore_light_tokens if cfg is not None else None,
    )
    ignore_temp = _merge_tokens(
        _PLUG_CHIP_TEMP_TOKENS,
        cfg.ignore_temp_tokens if cfg is not None else None,
    )
    custom_priority = [r.strip() for r in (cfg.room_priority if cfg is not None else []) if r.strip()]

    weather_text = ""
    cameras: list[dict[str, Any]] = []
    maintenance_raw: dict[str, dict[str, Any]] = {}
    micro_raw: dict[str, dict[str, Any]] = {}
    fan_on_for_box: dict[str, bool] = {}
    room_buckets: dict[str, dict[str, Any]] = {}

    def _ensure_room(area_id: str, area_name: str) -> dict[str, Any]:
        bucket = room_buckets.get(area_id)
        if bucket is None:
            bucket = {
                "id": area_id,
                "name": area_name,
                "devices": [],
                "temps": [],
                "hums": [],
                "fallback_temps": [],
                "fallback_hums": [],
                "occupancy": [],
                "has_camera": False,
                "camera_entity_id": "",
                "micro_notes": [],
            }
            room_buckets[area_id] = bucket
        return bucket

    for item in states:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("entity_id") or "").strip()
        if not eid or eid in hidden_ids:
            continue
        domain = eid.split(".", 1)[0]
        st = str(item.get("state") or "").strip()
        if domain != "camera" and st.lower() in ("unavailable", "unknown", ""):
            continue
        attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        fn = str(attrs.get("friendly_name") or eid)
        dc = str(attrs.get("device_class") or "").lower()
        unit = str(attrs.get("unit_of_measurement") or "").strip()
        low_all = f"{eid} {fn}".lower()

        if domain == "weather":
            if not weather_text:
                cond = _WEATHER_ZH_MAP.get(st.lower(), st)
                temp = attrs.get("temperature")
                weather_text = f"{cond} {int(round(float(temp)))}°C" if isinstance(temp, (int, float)) else cond
            continue

        area_pair = entity_to_area.get(eid)
        area_id, area_name = area_pair if area_pair else ("unassigned", "未分配")

        if domain == "camera":
            cam_name = _clean_short_name(fn, ())[:14] or eid
            conn_status = str(attrs.get("connection_status") or "").strip().lower()
            last_error = str(attrs.get("last_error") or "").strip()[:160]
            last_snap_err = str(attrs.get("last_snapshot_error") or "").strip()[:160]
            healthy = bool(st.lower() != "unavailable" and conn_status != "error")
            cameras.append(
                {
                    "entity_id": eid,
                    "name": cam_name,
                    "area_id": area_id,
                    "area_name": area_name,
                    "state": st,
                    "connection_status": conn_status,
                    "last_error": last_error,
                    "last_snapshot_error": last_snap_err,
                    "healthy": healthy,
                }
            )
            if not healthy and area_name != "备用":
                maintenance_raw[eid] = {
                    "entity_id": eid,
                    "name": cam_name,
                    "area_id": area_id,
                    "area_name": area_name,
                    "kind": "camera",
                    "severity": "crit",
                    "value": "离线" if st.lower() == "unavailable" else "异常",
                    "detail": (last_error or last_snap_err or "摄像机异常")[:40],
                    "sort_val": -1.0,
                }
            if area_id != "unassigned":
                rb = _ensure_room(area_id, area_name)
                rb["has_camera"] = True
                if not rb["camera_entity_id"]:
                    rb["camera_entity_id"] = eid
            continue

        if domain == "binary_sensor" and (dc in ("occupancy", "presence") or "有人" in fn):
            if area_id != "unassigned":
                rb = _ensure_room(area_id, area_name)
                rb["occupancy"].append(st == "on")
            continue

        # Collect maintenance items BEFORE exposed_ids filtering (battery/filter/fault are not exposed).
        if area_name != "备用":
            low_eid = eid.lower()
            low_st = st.lower()
            if not any(tok in low_all for tok in _MOBILE_DEVICE_TOKENS):
                is_batt_sensor = (
                    domain == "sensor"
                    and (dc == "battery" or ("battery_level" in low_eid and dc in ("", "enum")))
                    and dc not in ("energy", "voltage")
                    and "耗电量" not in fn
                    and "温度" not in fn
                )
                if is_batt_sensor:
                    try:
                        bnum = float(st.rstrip("%").strip())
                    except ValueError:
                        bnum = None
                    if bnum is not None and 0.0 <= bnum <= _BATTERY_LOW_THRESHOLD:
                        sev = "crit" if bnum <= _BATTERY_CRIT_THRESHOLD else "warn"
                        maintenance_raw[eid] = {
                            "entity_id": eid,
                            "name": _clean_maintenance_name(fn),
                            "area_id": area_id,
                            "area_name": area_name,
                            "kind": "battery",
                            "severity": sev,
                            "value": f"{int(round(bnum))}%",
                            "detail": "电量极低" if sev == "crit" else "电量不足",
                            "sort_val": bnum,
                        }
                    elif bnum is None and low_st in _LOW_BATTERY_ENUM_STATES:
                        maintenance_raw[eid] = {
                            "entity_id": eid,
                            "name": _clean_maintenance_name(fn),
                            "area_id": area_id,
                            "area_name": area_name,
                            "kind": "battery",
                            "severity": "warn",
                            "value": "电量低",
                            "detail": "请更换电池",
                            "sort_val": 15.0,
                        }
                elif domain == "binary_sensor" and dc == "battery" and low_st == "on":
                    maintenance_raw[eid] = {
                        "entity_id": eid,
                        "name": _clean_maintenance_name(fn),
                        "area_id": area_id,
                        "area_name": area_name,
                        "kind": "battery",
                        "severity": "crit",
                        "value": "电量低",
                        "detail": "请更换电池",
                        "sort_val": 10.0,
                    }

            if (
                domain == "sensor"
                and any(tok in low_all for tok in _CONSUMABLE_TOKENS)
                and (unit == "%" or "life_level" in low_eid or "剩余寿命" in fn or "剩余" in fn)
            ):
                try:
                    cnum = float(st.rstrip("%").strip())
                except ValueError:
                    cnum = None
                if cnum is not None and 0.0 <= cnum <= _CONSUMABLE_LOW_THRESHOLD:
                    sev = "crit" if cnum <= _CONSUMABLE_CRIT_THRESHOLD else "warn"
                    maintenance_raw[eid] = {
                        "entity_id": eid,
                        "name": _clean_maintenance_name(fn),
                        "area_id": area_id,
                        "area_name": area_name,
                        "kind": "consumable",
                        "severity": sev,
                        "value": f"{int(round(cnum))}%",
                        "detail": "耗材将尽" if sev == "crit" else "滤芯偏低",
                        "sort_val": cnum,
                    }

            if domain == "binary_sensor" and dc == "problem" and low_st == "on":
                maintenance_raw[eid] = {
                    "entity_id": eid,
                    "name": _clean_maintenance_name(fn),
                    "area_id": area_id,
                    "area_name": area_name,
                    "kind": "problem",
                    "severity": "crit",
                    "value": "告警",
                    "detail": "需要处理",
                    "sort_val": 0.0,
                }
            elif (
                domain == "sensor"
                and dc == "enum"
                and ("_fault_" in low_eid or low_eid.endswith("_fault") or "故障" in fn)
                and low_st not in _NORMAL_FAULT_STATES
            ):
                maintenance_raw[eid] = {
                    "entity_id": eid,
                    "name": _clean_maintenance_name(fn),
                    "area_id": area_id,
                    "area_name": area_name,
                    "kind": "fault",
                    "severity": "crit",
                    "value": st[:10],
                    "detail": "设备故障",
                    "sort_val": 0.0,
                }

        if use_exposed_filter and eid not in exposed_ids:
            continue

        if domain == "sensor" and dc in ("temperature", "humidity"):
            if dc == "temperature" and any(tok in low_all for tok in ignore_temp):
                continue
            try:
                num = float(st)
            except ValueError:
                continue
            micro_hit = ""
            for mkey in _MICRO_ENV_KEYS:
                if mkey in fn:
                    micro_hit = mkey
                    break
            if micro_hit:
                mrec = micro_raw.setdefault(
                    micro_hit,
                    {"label": micro_hit, "temp": None, "hum": None, "area_name": area_name},
                )
                if dc == "temperature":
                    mrec["temp"] = num
                else:
                    mrec["hum"] = num
                if area_id != "unassigned":
                    rb = _ensure_room(area_id, area_name)
                    if dc == "temperature":
                        rb["fallback_temps"].append(num)
                    else:
                        rb["fallback_hums"].append(num)
                    if micro_hit not in ("酒柜上层", "酒柜底层"):
                        note = f"{micro_hit}{_format_num(num, '°C')}" if dc == "temperature" else ""
                        if note and note not in rb["micro_notes"]:
                            rb["micro_notes"].append(note)
                continue
            if area_id != "unassigned":
                rb = _ensure_room(area_id, area_name)
                if dc == "temperature":
                    rb["temps"].append(num)
                else:
                    rb["hums"].append(num)
            continue

        if domain in _CONTROLLABLE_DOMAINS:
            if area_id == "unassigned":
                continue
            if domain == "light" and any(tok in low_all for tok in ignore_light):
                continue
            if domain == "cover" and ("airer" in low_all or "晾衣架" in fn):
                continue
            rb = _ensure_room(area_id, area_name)
            name = _clean_device_label(fn, domain)
            kind = _classify_device_kind(domain, name, eid)
            if domain == "cover":
                is_on = st in ("open", "opening")
                on_text, off_text = "已开", "已关"
            elif domain == "climate":
                is_on = st not in ("off", "unavailable", "unknown")
                on_text = _CLIMATE_ZH_MAP.get(st.lower(), "开启")
                off_text = "关闭"
            else:
                is_on = st == "on"
                on_text, off_text = "开启", "关闭"
            if "弱电箱风扇" in fn:
                fan_on_for_box["弱电箱"] = is_on
            rb["devices"].append(
                {
                    "entity_id": eid,
                    "domain": domain,
                    "name": name,
                    "kind": kind,
                    "state": st,
                    "on": is_on,
                    "on_text": on_text,
                    "off_text": off_text,
                    "area_id": area_id,
                    "area_name": area_name,
                }
            )

    micro_envs: list[dict[str, str]] = []
    wine_main = micro_raw.get("酒柜")
    wine_top = micro_raw.get("酒柜上层")
    wine_bot = micro_raw.get("酒柜底层")
    if wine_main or wine_top or wine_bot:
        sub_parts: list[str] = []
        if wine_top and wine_top.get("temp") is not None:
            sub_parts.append(f"上{_format_num(wine_top['temp'], '°')}")
        if wine_bot and wine_bot.get("temp") is not None:
            sub_parts.append(f"底{_format_num(wine_bot['temp'], '°')}")
        base_temp = (
            wine_main["temp"]
            if (wine_main and wine_main.get("temp") is not None)
            else (wine_top["temp"] if (wine_top and wine_top.get("temp") is not None) else None)
        )
        base_hum = (
            wine_main["hum"]
            if (wine_main and wine_main.get("hum") is not None)
            else (wine_top["hum"] if (wine_top and wine_top.get("hum") is not None) else None)
        )
        if base_hum is not None:
            sub_parts.append(f"{int(round(base_hum))}%")
        micro_envs.append(
            {
                "name": "酒柜",
                "temp": _format_num(base_temp, "°C") if base_temp is not None else "--",
                "sub": " · ".join(sub_parts),
                "area_name": (wine_main or wine_top or wine_bot or {}).get("area_name", ""),
            }
        )
    for box_key in ("干燥箱", "弱电箱"):
        mrec = micro_raw.get(box_key)
        if not mrec:
            continue
        sub_parts = []
        if mrec.get("hum") is not None:
            sub_parts.append(f"湿度 {int(round(mrec['hum']))}%")
        if box_key in fan_on_for_box:
            sub_parts.append("风扇开" if fan_on_for_box[box_key] else "风扇关")
        elif mrec.get("area_name"):
            sub_parts.append(str(mrec["area_name"]))
        micro_envs.append(
            {
                "name": box_key,
                "temp": _format_num(mrec["temp"], "°C") if mrec.get("temp") is not None else "--",
                "sub": " · ".join(sub_parts),
                "area_name": str(mrec.get("area_name") or ""),
            }
        )

    def _room_sort_key(bucket: dict[str, Any]) -> tuple[int, int, str]:
        rname = bucket["name"]
        if rname in custom_priority:
            return (0, custom_priority.index(rname), rname)
        if rname in _ROOM_ORDER_DEFAULTS:
            return (1, _ROOM_ORDER_DEFAULTS.index(rname), rname)
        if rname in ("备用", "未分配"):
            return (3, 0, rname)
        return (2, 0, rname)

    rooms_out: list[dict[str, Any]] = []
    active_devices: list[dict[str, Any]] = []
    for bucket in sorted(room_buckets.values(), key=_room_sort_key):
        devs = bucket["devices"]
        if not devs and not bucket["has_camera"] and not bucket["temps"] and not bucket["fallback_temps"]:
            continue
        devs.sort(key=lambda d: (0 if d["on"] else 1, 0 if d["domain"] == "light" else 1, d["name"]))
        on_devs = [d for d in devs if d["on"]]
        active_devices.extend(on_devs)

        t_list = bucket["temps"] or bucket["fallback_temps"]
        h_list = bucket["hums"] or bucket["fallback_hums"]
        t_str = _format_num(t_list[0], "°C") if t_list else ""
        h_str = f"{int(round(h_list[0]))}%" if h_list else ""

        meta_parts: list[str] = []
        if h_str:
            meta_parts.append(f"湿度 {h_str}")
        if bucket["occupancy"]:
            meta_parts.append("有人" if any(bucket["occupancy"]) else "无人")
        meta_parts.extend(bucket["micro_notes"][:2])
        if bucket["has_camera"]:
            meta_parts.append("摄像机在线")

        rooms_out.append(
            {
                "id": bucket["id"],
                "name": bucket["name"],
                "temp": t_str,
                "hum": h_str,
                "meta": " · ".join(meta_parts) if meta_parts else (f"{len(devs)} 个设备" if devs else ""),
                "has_camera": bool(bucket["has_camera"]),
                "camera_entity_id": bucket["camera_entity_id"],
                "on_count": len(on_devs),
                "device_count": len(devs),
                "quick_queries": _build_room_quick_queries(
                    bucket["name"],
                    devs,
                    has_camera=bool(bucket["has_camera"]),
                    has_temp=bool(t_str),
                ),
                "devices": devs,
            }
        )

    active_devices.sort(key=lambda d: (0 if d["domain"] == "light" else 1, d["area_name"], d["name"]))

    def _maint_sort_key(entry: dict[str, Any]) -> tuple[int, int, float, str, str]:
        sev_rank = 0 if entry.get("severity") == "crit" else 1
        kind = str(entry.get("kind") or "")
        if kind in ("problem", "fault", "camera"):
            kind_rank = 0
        elif kind == "battery":
            kind_rank = 1
        else:
            kind_rank = 2
        return (
            sev_rank,
            kind_rank,
            float(entry.get("sort_val") or 0.0),
            str(entry.get("area_name") or ""),
            str(entry.get("name") or ""),
        )

    maintenance_items: list[dict[str, Any]] = []
    for entry in sorted(maintenance_raw.values(), key=_maint_sort_key)[:12]:
        clean_entry = dict(entry)
        clean_entry.pop("sort_val", None)
        maintenance_items.append(clean_entry)

    return {
        "ok": True,
        "error": "",
        "updated_at": time.strftime("%H:%M:%S"),
        "weather": weather_text,
        "active_devices": active_devices,
        "maintenance_items": maintenance_items,
        "micro_envs": micro_envs[:4],
        "cameras": cameras[:4],
        "rooms": rooms_out,
    }


class DeskRoomsStore:
    """Thread-safe TTL-first HA room store and serialized per-camera snapshot cache."""

    def __init__(
        self,
        ha_cfg: HaApiConfig,
        desk_cfg: DeskConsoleConfig,
        *,
        fetch_states_fn: Callable[[], list[dict[str, Any]]] | None = None,
        fetch_camera_fn: Callable[[str], bytes] | None = None,
        fetch_registry_fn: Callable[[], dict[str, Any]] | None = None,
        call_service_fn: Callable[[str, str, dict[str, Any]], None] | None = None,
        registry_ttl_sec: float = 60.0,
        camera_cache_dir: str | None = None,
        clock_fn: Callable[[], float] = time.time,
        logger: logging.Logger | None = None,
    ) -> None:
        self.ha_cfg = ha_cfg
        self.desk_cfg = desk_cfg
        self._fetch_states_fn = fetch_states_fn
        self._fetch_camera_fn = fetch_camera_fn
        self._fetch_registry_fn = fetch_registry_fn
        self._call_service_fn = call_service_fn
        self._registry_ttl_sec = max(5.0, float(registry_ttl_sec))
        self._clock_fn = clock_fn
        self._logger = logger or _LOGGER

        if camera_cache_dir is None and fetch_camera_fn is None:
            self._camera_cache_dir: str | None = os.path.expanduser("~/.cache/turing-screen/desk_cameras")
        else:
            self._camera_cache_dir = camera_cache_dir

        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()
        self._cam_locks_guard = threading.Lock()
        self._cam_locks: dict[str, threading.Lock] = {}
        self._camera_cache: dict[str, tuple[str, bytes, float]] = {}
        self._camera_meta_map: dict[str, dict[str, Any]] = {}
        self._rooms_seq = 0
        self._rooms_last_ts = 0.0
        self._registry_last_ts = 0.0
        self._registry_cache: dict[str, Any] = {}
        self._controllable_map: dict[str, dict[str, Any]] = {}
        self._rooms_payload: dict[str, Any] = {
            "seq": 0,
            "ok": False,
            "error": "",
            "updated_at": "",
            "weather": "",
            "active_devices": [],
            "maintenance_items": [],
            "micro_envs": [],
            "cameras": [],
            "rooms": [],
        }

    def _is_ha_configured(self) -> bool:
        return bool(self.ha_cfg.enabled and self.ha_cfg.url and self.ha_cfg.token)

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

    def current_rooms_seq(self) -> int:
        with self._lock:
            return self._rooms_seq

    def _get_camera_lock(self, clean_eid: str) -> threading.Lock:
        with self._cam_locks_guard:
            lock = self._cam_locks.get(clean_eid)
            if lock is None:
                lock = threading.Lock()
                self._cam_locks[clean_eid] = lock
            return lock

    def _fetch_states_default(self) -> list[dict[str, Any]]:
        resp = self._get_client().get(
            "/api/states",
            headers={"Authorization": f"Bearer {self.ha_cfg.token}"},
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def _get_registry(self, *, force: bool = False) -> dict[str, Any]:
        now = float(self._clock_fn())
        with self._lock:
            if (
                not force
                and self._registry_last_ts > 0.0
                and (now - self._registry_last_ts) < self._registry_ttl_sec
            ):
                return self._registry_cache
        if self._fetch_registry_fn is not None:
            reg = self._fetch_registry_fn() or {}
        elif self._is_ha_configured():
            reg = fetch_ha_ws_registry(self.ha_cfg.url, self.ha_cfg.token)
        else:
            reg = {}
        with self._lock:
            if reg or not self._registry_cache:
                self._registry_cache = reg
            self._registry_last_ts = float(self._clock_fn())
            return self._registry_cache

    def get_rooms_snapshot(
        self,
        *,
        force: bool = False,
        refresh_registry: bool = False,
    ) -> dict[str, Any]:
        ttl = max(2.0, float(self.desk_cfg.monitor_ttl_sec))
        now = float(self._clock_fn())
        with self._lock:
            if (
                not force
                and not refresh_registry
                and self._rooms_last_ts > 0.0
                and (now - self._rooms_last_ts) < ttl
            ):
                return dict(self._rooms_payload)

        if self._fetch_states_fn is None and not self._is_ha_configured():
            return self._set_rooms_error("HA 未配置")
        try:
            reg = self._get_registry(force=refresh_registry)
            states = (
                self._fetch_states_fn()
                if self._fetch_states_fn is not None
                else self._fetch_states_default()
            )
            data = build_ha_rooms_snapshot(states, reg, self.desk_cfg)
            cams_enriched: list[dict[str, Any]] = []
            cam_meta_map: dict[str, dict[str, Any]] = {}
            for cam in data.get("cameras") or []:
                cam_copy = dict(cam)
                ceid = str(cam_copy.get("entity_id") or "")
                ts = self.get_camera_snapshot_time(ceid) if ceid else 0.0
                cam_copy["last_snapshot_ts"] = int(ts) if ts > 0 else 0
                cam_copy["last_snapshot_at"] = (
                    time.strftime("%H:%M:%S", time.localtime(ts)) if ts > 0 else ""
                )
                cams_enriched.append(cam_copy)
                if ceid:
                    cam_meta_map[ceid] = {
                        "healthy": bool(cam_copy.get("healthy", True)),
                        "connection_status": str(cam_copy.get("connection_status") or ""),
                        "last_error": str(cam_copy.get("last_error") or ""),
                        "last_snapshot_error": str(cam_copy.get("last_snapshot_error") or ""),
                    }
            data["cameras"] = cams_enriched
            ctrl_map: dict[str, dict[str, Any]] = {}
            for room in data.get("rooms") or []:
                for dev in room.get("devices") or []:
                    eid = str(dev.get("entity_id") or "")
                    if eid:
                        ctrl_map[eid] = {"domain": dev.get("domain"), "on": bool(dev.get("on"))}

            cmp_next = {k: v for k, v in data.items() if k != "updated_at"}
            with self._lock:
                cmp_prev = {k: v for k, v in self._rooms_payload.items() if k not in ("seq", "updated_at")}
                if cmp_next != cmp_prev or self._rooms_seq == 0:
                    self._rooms_seq += 1
                data["seq"] = self._rooms_seq
                self._rooms_payload = data
                self._controllable_map = ctrl_map
                self._camera_meta_map = cam_meta_map
                self._rooms_last_ts = float(self._clock_fn())
                return dict(self._rooms_payload)
        except Exception as exc:
            msg = _scrub_secret(str(exc), self.ha_cfg.token)
            self._logger.warning("Desk HA rooms fetch failed: %s", msg)
            return self._set_rooms_error(msg)

    def _set_rooms_error(self, msg: str) -> dict[str, Any]:
        clean = _scrub_secret(msg, self.ha_cfg.token)
        with self._lock:
            if clean != self._rooms_payload.get("error"):
                self._rooms_seq += 1
            nxt = dict(self._rooms_payload)
            nxt["ok"] = False
            nxt["error"] = clean
            nxt["seq"] = self._rooms_seq
            self._rooms_payload = nxt
            self._rooms_last_ts = float(self._clock_fn())
            return dict(self._rooms_payload)

    def toggle_entity(self, entity_id: str, action: str = "toggle") -> tuple[int, dict[str, Any]]:
        clean_eid = (entity_id or "").strip()
        clean_action = (action or "toggle").strip().lower()
        if not _CONTROLLABLE_ENTITY_RE.fullmatch(clean_eid):
            return 400, {"ok": False, "error": "Invalid entity_id"}
        if clean_action not in ("toggle", "turn_on", "turn_off"):
            return 400, {"ok": False, "error": "Invalid action"}

        ttl = max(2.0, float(self.desk_cfg.monitor_ttl_sec))
        now = float(self._clock_fn())
        with self._lock:
            needs_refresh = (
                not self._controllable_map
                or self._rooms_last_ts <= 0.0
                or (now - self._rooms_last_ts) >= ttl
            )
            info = self._controllable_map.get(clean_eid)
        if needs_refresh:
            self.get_rooms_snapshot(force=True, refresh_registry=False)
            with self._lock:
                info = self._controllable_map.get(clean_eid)
        if info is None:
            return 404, {"ok": False, "error": "Entity not controllable or not exposed"}

        domain = str(info["domain"])
        currently_on = bool(info["on"])
        if domain == "cover":
            if clean_action == "turn_off" or (clean_action == "toggle" and currently_on):
                service = "close_cover"
            else:
                service = "open_cover"
        elif domain == "climate":
            if clean_action == "turn_off" or (clean_action == "toggle" and currently_on):
                service = "turn_off"
            else:
                service = "turn_on"
        else:
            service = clean_action

        if self._call_service_fn is None and not self._is_ha_configured():
            return 503, {"ok": False, "error": "HA 未配置"}
        try:
            if self._call_service_fn is not None:
                self._call_service_fn(domain, service, {"entity_id": clean_eid})
            else:
                resp = self._get_client().post(
                    f"/api/services/{domain}/{service}",
                    headers={
                        "Authorization": f"Bearer {self.ha_cfg.token}",
                        "Content-Type": "application/json",
                    },
                    json={"entity_id": clean_eid},
                )
                resp.raise_for_status()
        except Exception as exc:
            msg = _scrub_secret(str(exc), self.ha_cfg.token)
            self._logger.warning("Desk HA service %s.%s failed: %s", domain, service, msg)
            return 502, {"ok": False, "error": msg}

        if self._call_service_fn is None:
            time.sleep(0.25)
        fresh = self.get_rooms_snapshot(force=True, refresh_registry=False)
        return 200, {
            "ok": True,
            "entity_id": clean_eid,
            "service": f"{domain}.{service}",
            "rooms": fresh,
        }

    def _camera_cache_paths(self, clean_eid: str) -> tuple[str, str] | None:
        if not self._camera_cache_dir:
            return None
        safe_id = clean_eid.replace(".", "__")
        return (
            os.path.join(self._camera_cache_dir, f"{safe_id}.img"),
            os.path.join(self._camera_cache_dir, f"{safe_id}.meta.json"),
        )

    def _load_camera_cache_from_disk(self, clean_eid: str) -> tuple[str, bytes, float] | None:
        paths = self._camera_cache_paths(clean_eid)
        if paths is None:
            return None
        img_path, meta_path = paths
        try:
            if not (os.path.isfile(img_path) and os.path.isfile(meta_path)):
                return None
            with open(meta_path, "r", encoding="utf-8") as fp:
                meta = json.load(fp)
            with open(img_path, "rb") as fp:
                data = fp.read()
            if not data:
                return None
            ctype = str((meta or {}).get("ctype") or _sniff_image_mime(data))
            ts = float((meta or {}).get("ts") or os.path.getmtime(img_path))
            return ctype, data, ts
        except Exception:
            return None

    def _save_camera_cache_to_disk(self, clean_eid: str, ctype: str, data: bytes, ts: float) -> None:
        paths = self._camera_cache_paths(clean_eid)
        if paths is None or not self._camera_cache_dir:
            return
        img_path, meta_path = paths
        try:
            os.makedirs(self._camera_cache_dir, exist_ok=True)
            img_tmp = f"{img_path}.tmp"
            meta_tmp = f"{meta_path}.tmp"
            with open(img_tmp, "wb") as fp:
                fp.write(data)
            os.replace(img_tmp, img_path)
            with open(meta_tmp, "w", encoding="utf-8") as fp:
                json.dump({"ctype": ctype, "ts": ts}, fp)
            os.replace(meta_tmp, meta_path)
        except OSError:
            pass

    def get_camera_snapshot_time(self, entity_id: str) -> float:
        clean = (entity_id or "").strip()
        if not _CAMERA_ENTITY_RE.fullmatch(clean):
            return 0.0
        with self._lock:
            cached = self._camera_cache.get(clean)
            if cached is not None:
                return float(cached[2])
        paths = self._camera_cache_paths(clean)
        if paths is None:
            return 0.0
        img_path, meta_path = paths
        try:
            if not (os.path.isfile(img_path) and os.path.isfile(meta_path)):
                return 0.0
            with open(meta_path, "r", encoding="utf-8") as fp:
                meta = json.load(fp)
            return float((meta or {}).get("ts") or os.path.getmtime(img_path))
        except Exception:
            return 0.0

    def get_cached_camera_snapshot(self, entity_id: str) -> tuple[int, str, bytes, float]:
        clean = (entity_id or "").strip()
        if not _CAMERA_ENTITY_RE.fullmatch(clean):
            return (
                400,
                "application/json; charset=utf-8",
                json.dumps({"ok": False, "error": "Invalid camera entity_id"}, ensure_ascii=False).encode("utf-8"),
                0.0,
            )
        with self._lock:
            cached = self._camera_cache.get(clean)
            if cached is not None:
                return 200, cached[0], cached[1], float(cached[2])
        loaded = self._load_camera_cache_from_disk(clean)
        if loaded is not None:
            with self._lock:
                self._camera_cache[clean] = loaded
            return 200, loaded[0], loaded[1], float(loaded[2])
        return (
            404,
            "application/json; charset=utf-8",
            json.dumps({"ok": False, "error": "No cached camera snapshot"}, ensure_ascii=False).encode("utf-8"),
            0.0,
        )

    def _camera_error_response(
        self,
        clean_eid: str,
        status: int,
        message: str,
    ) -> tuple[int, str, bytes, dict[str, str]]:
        clean_msg = _scrub_secret(message, self.ha_cfg.token)
        with self._lock:
            meta = dict(self._camera_meta_map.get(clean_eid) or {})
        detail_parts = [
            str(p).strip()
            for p in (meta.get("last_error"), meta.get("last_snapshot_error"))
            if p and str(p).strip()
        ]
        err_text = clean_msg
        if detail_parts:
            dedup: list[str] = []
            for p in detail_parts:
                p_clean = _scrub_secret(p, self.ha_cfg.token)
                if p_clean not in dedup and p_clean not in err_text:
                    dedup.append(p_clean)
            if dedup:
                err_text = f"{clean_msg} ({'; '.join(dedup)})"
        has_cache = self.get_camera_snapshot_time(clean_eid) > 0.0
        headers: dict[str, str] = {}
        if has_cache:
            headers["X-Camera-Has-Cache"] = "1"
        body = json.dumps(
            {
                "ok": False,
                "error": err_text,
                "has_cache": has_cache,
                "connection_status": str(meta.get("connection_status") or ""),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        return status, "application/json; charset=utf-8", body, headers

    def fetch_camera_snapshot(
        self,
        entity_id: str,
        *,
        max_bytes: int = 1024 * 1024,
        cached_only: bool = False,
    ) -> tuple[int, str, bytes, dict[str, str]]:
        clean = (entity_id or "").strip()
        if not _CAMERA_ENTITY_RE.fullmatch(clean):
            return (
                400,
                "application/json; charset=utf-8",
                json.dumps({"ok": False, "error": "Invalid camera entity_id"}, ensure_ascii=False).encode("utf-8"),
                {},
            )

        if cached_only:
            code, ctype, body, ts = self.get_cached_camera_snapshot(clean)
            headers: dict[str, str] = {}
            if code == 200 and ts > 0.0:
                headers["X-Snapshot-Time"] = time.strftime("%H:%M:%S", time.localtime(ts))
            return code, ctype, body, headers

        if self._fetch_camera_fn is None and not self._is_ha_configured():
            return self._camera_error_response(clean, 503, "Camera proxy unavailable (HA not configured)")

        with self._get_camera_lock(clean):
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
                            return self._camera_error_response(
                                clean,
                                int(resp.status_code),
                                f"Camera HTTP {resp.status_code}",
                            )
                        header_ctype = resp.headers.get("content-type", "")
                        buf = bytearray()
                        for chunk in resp.iter_bytes():
                            buf.extend(chunk)
                            if len(buf) > max_bytes:
                                return self._camera_error_response(
                                    clean,
                                    502,
                                    "Camera snapshot exceeds 1 MiB",
                                )
                        data = bytes(buf)
            except httpx.HTTPStatusError as exc:
                return self._camera_error_response(
                    clean,
                    int(exc.response.status_code),
                    f"Camera HTTP {exc.response.status_code}",
                )
            except Exception as exc:
                return self._camera_error_response(clean, 502, f"Camera fetch failed: {exc}")

            if not data:
                return self._camera_error_response(clean, 502, "Empty camera frame")
            if len(data) > max_bytes:
                return self._camera_error_response(clean, 502, "Camera snapshot exceeds 1 MiB")

            ctype = _sniff_image_mime(data, header_ctype)
            now_ts = float(self._clock_fn())
            with self._lock:
                self._camera_cache[clean] = (ctype, data, now_ts)
            self._save_camera_cache_to_disk(clean, ctype, data, now_ts)
            return (
                200,
                ctype,
                data,
                {"X-Snapshot-Time": time.strftime("%H:%M:%S", time.localtime(now_ts))},
            )
