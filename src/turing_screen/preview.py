"""FastAPI local virtual screen preview server and interactive control UI."""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
import io

from fastapi import FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import HTMLResponse
from PIL import Image
from pydantic import BaseModel, Field

from .app import DisplayRuntime
from .mcp_server import LocalRuntimeBackend, create_mcp_server
from .state import CardItem

try:
    from mcp.server.transport_security import TransportSecuritySettings
except ImportError:  # pragma: no cover
    TransportSecuritySettings = None  # type: ignore[assignment]


class PageRequest(BaseModel):
    page_id: str


class BrightnessRequest(BaseModel):
    brightness: int = Field(ge=0, le=100)


class PowerRequest(BaseModel):
    on: bool


class NoticeRequest(BaseModel):
    title: str = "测试通知"
    body: str = "来自浏览器虚拟屏预览的测试插播消息。"
    level: str = "info"
    duration_sec: float = Field(default=8.0, ge=0.0, le=3600.0)


class CardItemRequest(BaseModel):
    label: str
    value: str
    unit: str = ""
    color: str = ""


class CardRequest(BaseModel):
    title: str
    items: list[CardItemRequest] = Field(default_factory=list)
    chart_values: list[float] = Field(default_factory=list)
    footer: str = ""
    duration_sec: float = Field(default=15.0, ge=0.0, le=3600.0)


class ImageBase64Request(BaseModel):
    image_base64: str
    caption: str = ""
    duration_sec: float = Field(default=15.0, ge=0.0, le=3600.0)


class SensorRequest(BaseModel):
    key: str
    value: str
    unit: str | None = None
    label: str | None = None


class ControlRequest(BaseModel):
    page_id: str | None = None
    brightness: int | None = Field(default=None, ge=0, le=100)
    power: bool | None = None
    clear_overlay: bool = False
    auto_rotate: bool | None = None
    chart_theme: str | None = None


class HaChartSeriesRequest(BaseModel):
    entity_id: str
    label: str = ""
    unit: str = ""
    color: str = ""
    decimals: int = 1
    min_span: float | None = None
    sub_entity_id: str | None = None
    sub_unit: str = ""
    sub_decimals: int | None = None
    sub_text: str = ""


class HaChartRequest(BaseModel):
    title: str = "传感器趋势"
    series: list[HaChartSeriesRequest] = Field(default_factory=list)
    hours: float = Field(default=24.0, ge=0.5, le=168.0)
    duration_sec: float = Field(default=30.0, ge=3.0, le=300.0)
    status_entity_id: str | None = None
    status_label: str = ""
    status_entity_id2: str | None = None
    status_label2: str = ""
    toggle: bool = True
    chart_key: str | None = None
    theme: str = ""


class HaCameraRequest(BaseModel):
    entity_id: str
    caption: str = "门前画面"
    duration_sec: float = Field(default=20.0, ge=3.0, le=300.0)
    toggle: bool = True
    overlay_key: str | None = None


_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Turing 3.5" 虚拟屏预览</title>
  <style>
    :root { color-scheme: dark; }
    body {
      margin: 0; padding: 24px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: #070b14; color: #e2e8f0;
      display: flex; flex-direction: column; align-items: center; gap: 20px;
    }
    h1 { margin: 0; font-size: 20px; font-weight: 600; color: #f8fafc; }
    .sub { color: #94a3b8; font-size: 13px; margin-top: 4px; }
    .layout { display: flex; flex-wrap: wrap; gap: 24px; justify-content: center; max-width: 980px; width: 100%; }
    .bezel {
      background: #111827; border: 2px solid #26324d; border-radius: 18px;
      padding: 16px; box-shadow: 0 20px 50px rgba(0,0,0,0.55);
      display: flex; flex-direction: column; align-items: center; gap: 10px;
    }
    #screen-img {
      width: 480px; height: 320px; max-width: 100%; height: auto;
      border-radius: 6px; border: 1px solid #334155; background: #000;
      image-rendering: auto;
    }
    .panel {
      flex: 1; min-width: 300px; max-width: 400px;
      background: #0f172a; border: 1px solid #1e293b; border-radius: 14px;
      padding: 16px; display: flex; flex-direction: column; gap: 14px;
    }
    .section-title { font-size: 13px; font-weight: 600; color: #94a3b8; margin-bottom: 6px; }
    .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    button {
      background: #1e293b; color: #f8fafc; border: 1px solid #334155;
      border-radius: 8px; padding: 7px 12px; cursor: pointer; font-size: 13px;
    }
    button:hover { background: #334155; }
    button.active { background: #0284c7; border-color: #38bdf8; }
    button.warn { background: #92400e; border-color: #f59e0b; }
    input[type="text"], textarea, select {
      width: 100%; box-sizing: border-box;
      background: #020617; color: #f8fafc; border: 1px solid #334155;
      border-radius: 8px; padding: 7px 10px; font-size: 13px; font-family: inherit;
    }
    .status-grid {
      display: grid; grid-template-columns: 1fr 1fr; gap: 8px;
      font-size: 12px; color: #cbd5e1;
    }
    .stat-box {
      background: #090f1d; border: 1px solid #1e293b; border-radius: 8px; padding: 8px 10px;
    }
    .stat-k { color: #64748b; font-size: 11px; }
    .stat-v { font-weight: 600; margin-top: 2px; }
  </style>
</head>
<body>
  <div style="text-align:center">
    <h1>Turing 3.5&quot; Smart Screen · 虚拟屏预览与控制台</h1>
    <div class="sub">480×320 实时画面同步（无真机也可完整预览排版与动画）</div>
  </div>

  <div class="layout">
    <div class="bezel">
      <img id="screen-img" src="/preview/frame.png" width="480" height="320" alt="Virtual Screen" />
      <div class="sub" id="frame-meta">正在连接...</div>
    </div>

    <div class="panel">
      <div>
        <div class="section-title">运行状态</div>
        <div class="status-grid">
          <div class="stat-box"><div class="stat-k">串口硬件</div><div class="stat-v" id="st-hw">-</div></div>
          <div class="stat-box"><div class="stat-k">当前页面</div><div class="stat-v" id="st-page">-</div></div>
          <div class="stat-box"><div class="stat-k">背光状态</div><div class="stat-v" id="st-power">-</div></div>
          <div class="stat-box"><div class="stat-k">脏矩形传输</div><div class="stat-v" id="st-perf">-</div></div>
        </div>
      </div>

      <div>
        <div class="section-title">页面切换</div>
        <div class="row" id="page-buttons"></div>
      </div>

      <div>
        <div class="section-title">背光与电源 (<span id="br-label">80</span>%)</div>
        <div class="row">
          <input id="br-slider" type="range" min="0" max="100" value="80" style="flex:1" />
          <button id="btn-power-on">亮屏</button>
          <button id="btn-power-off">息屏</button>
        </div>
      </div>

      <div>
        <div class="section-title">模拟远程通知插播</div>
        <div style="display:flex;flex-direction:column;gap:8px;">
          <input id="nt-title" type="text" value="门口有人按门铃" />
          <textarea id="nt-body" rows="2">快递员正在门口等待，请查看手机门禁或前门画面。</textarea>
          <div class="row">
            <select id="nt-level" style="flex:1">
              <option value="info">普通通知 (info)</option>
              <option value="warn">提醒 (warn)</option>
              <option value="alert">告警 (alert)</option>
            </select>
            <button id="btn-notice" class="active">发送插播 (8s)</button>
            <button id="btn-card">测试动态卡片</button>
            <button id="btn-clear">恢复</button>
          </div>
        </div>
      </div>
    </div>
  </div>

  <script>
    const imgEl = document.getElementById('screen-img');
    const brSlider = document.getElementById('br-slider');
    const brLabel = document.getElementById('br-label');
    let currentPages = [];

    async function postJson(url, payload) {
      await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: payload ? JSON.stringify(payload) : '{}'
      });
      refreshFrame();
      refreshStatus();
    }

    function refreshFrame() {
      imgEl.src = '/preview/frame.png?t=' + Date.now();
    }

    async function refreshStatus() {
      try {
        const res = await fetch('/preview/status');
        const st = await res.json();
        document.getElementById('st-hw').textContent = st.hardware_connected ? `已连接 (${st.hardware_port})` : '仅虚拟预览';
        document.getElementById('st-page').textContent = st.overlay_active ? `${st.active_page_id} [插播中]` : st.active_page_id;
        document.getElementById('st-power').textContent = st.screen_on ? `开启 (${st.brightness}%)` : '已息屏';
        if (st.last_present) {
          document.getElementById('st-perf').textContent =
            `${(st.last_present.bytes_sent/1024).toFixed(1)} KB / ${st.last_present.elapsed_ms} ms`;
        } else {
          document.getElementById('st-perf').textContent = '虚拟渲染中';
        }
        document.getElementById('frame-meta').textContent =
          `${st.system.hostname} (${st.system.platform}) · CPU ${st.system.cpu_percent}% · MEM ${st.system.mem_percent}%`;

        brSlider.value = st.brightness;
        brLabel.textContent = st.brightness;

        const container = document.getElementById('page-buttons');
        if (JSON.stringify(currentPages) !== JSON.stringify(st.page_ids) || container.dataset.active !== st.active_page_id) {
          currentPages = st.page_ids;
          container.dataset.active = st.active_page_id;
          container.innerHTML = '';
          st.page_ids.forEach(pid => {
            const btn = document.createElement('button');
            btn.textContent = pid;
            if (pid === st.active_page_id) btn.className = 'active';
            btn.onclick = () => postJson('/preview/page', { page_id: pid });
            container.appendChild(btn);
          });
        }
      } catch (e) {}
    }

    brSlider.addEventListener('input', () => { brLabel.textContent = brSlider.value; });
    brSlider.addEventListener('change', () => postJson('/preview/brightness', { brightness: Number(brSlider.value) }));
    document.getElementById('btn-power-on').onclick = () => postJson('/preview/power', { on: true });
    document.getElementById('btn-power-off').onclick = () => postJson('/preview/power', { on: false });
    document.getElementById('btn-clear').onclick = () => postJson('/preview/clear-overlay');
    document.getElementById('btn-notice').onclick = () => postJson('/preview/demo-notice', {
      title: document.getElementById('nt-title').value,
      body: document.getElementById('nt-body').value,
      level: document.getElementById('nt-level').value,
      duration_sec: 8
    });
    document.getElementById('btn-card').onclick = () => postJson('/api/card', {
      title: 'AI 动态卡片示例',
      items: [
        { label: '构建状态', value: 'PASS', color: '#34D399' },
        { label: '耗时', value: '12.4', unit: 's', color: '#38BDF8' },
        { label: '任务队列', value: '3/3', color: '#A78BFA' },
        { label: '当前功耗', value: '312', unit: 'W', color: '#FBBF24' }
      ],
      chart_values: [18, 25, 42, 37, 55, 48, 30, 22],
      footer: '由 HTTP /api/card 或 MCP screen_render_card 生成',
      duration_sec: 8
    });

    setInterval(refreshFrame, 800);
    setInterval(refreshStatus, 1000);
    refreshStatus();
  </script>
</body>
</html>
"""


def create_app(runtime: DisplayRuntime, manage_lifecycle: bool = True) -> FastAPI:
    """Create FastAPI preview application bound to DisplayRuntime."""
    mcp_server = create_mcp_server(LocalRuntimeBackend(runtime))
    mcp_kwargs: dict[str, object] = {
        "streamable_http_path": "/mcp",
        "stateless_http": True,
        "json_response": True,
    }
    if TransportSecuritySettings is not None:
        mcp_kwargs["transport_security"] = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    mcp_subapp = mcp_server.streamable_http_app(**mcp_kwargs)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if manage_lifecycle:
            runtime.start()
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            if manage_lifecycle:
                runtime.stop()

    app = FastAPI(title="Turing 3.5 Virtual Screen Preview", lifespan=lifespan)
    app.state.runtime = runtime
    app.state.mcp_server = mcp_server

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(_INDEX_HTML)

    @app.get("/preview/frame.png")
    def get_frame() -> Response:
        png = runtime.get_latest_png()
        return Response(
            content=png,
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/preview/status")
    def get_status() -> dict[str, object]:
        return runtime.state.snapshot_status()

    @app.post("/preview/page")
    def set_page(req: PageRequest) -> dict[str, str]:
        try:
            active = runtime.set_page(req.page_id)
            return {"active_page_id": active}
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/preview/brightness")
    def set_brightness(req: BrightnessRequest) -> dict[str, int]:
        val = runtime.set_brightness(req.brightness)
        return {"brightness": val}

    @app.post("/preview/power")
    def set_power(req: PowerRequest) -> dict[str, bool]:
        on = runtime.set_power(req.on)
        return {"screen_on": on}

    @app.post("/preview/demo-notice")
    def trigger_demo_notice(req: NoticeRequest) -> dict[str, bool]:
        runtime.show_notice(
            title=req.title,
            body=req.body,
            level=req.level,
            duration_sec=req.duration_sec,
        )
        return {"ok": True}

    @app.post("/preview/clear-overlay")
    def clear_overlay() -> dict[str, bool]:
        runtime.clear_overlay()
        return {"ok": True}

    # --- Public Remote Display & Stream Deck HTTP API ---

    @app.get("/api/status")
    def api_status() -> dict[str, object]:
        return runtime.state.snapshot_status()

    @app.get("/api/frame.png")
    def api_frame() -> Response:
        return Response(
            content=runtime.get_latest_png(),
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/notify")
    def api_notify(req: NoticeRequest) -> dict[str, bool]:
        runtime.show_notice(
            title=req.title,
            body=req.body,
            level=req.level,
            duration_sec=req.duration_sec,
        )
        return {"ok": True}

    @app.post("/api/card")
    def api_card(req: CardRequest) -> dict[str, bool]:
        items = [
            CardItem(label=i.label, value=i.value, unit=i.unit, color=i.color)
            for i in req.items
        ]
        runtime.show_card(
            title=req.title,
            items=items,
            chart_values=req.chart_values,
            footer=req.footer,
            duration_sec=req.duration_sec,
        )
        return {"ok": True}

    @app.post("/api/image")
    async def api_image_upload(
        file: UploadFile = File(...),
        caption: str = Form(default=""),
        duration_sec: float = Form(default=15.0),
    ) -> dict[str, bool]:
        raw = await file.read()
        try:
            img = Image.open(io.BytesIO(raw)).convert("RGB")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid image file: {exc}") from exc
        runtime.show_image(img, caption=caption, duration_sec=duration_sec)
        return {"ok": True}

    @app.post("/api/image/base64")
    def api_image_base64(req: ImageBase64Request) -> dict[str, bool]:
        b64 = req.image_base64.strip()
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        try:
            raw = base64.b64decode(b64)
            img = Image.open(io.BytesIO(raw)).convert("RGB")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid base64 image: {exc}") from exc
        runtime.show_image(img, caption=req.caption, duration_sec=req.duration_sec)
        return {"ok": True}

    @app.post("/api/sensor")
    def api_sensor(req: SensorRequest) -> dict[str, bool]:
        runtime.set_sensor(req.key, req.value, unit=req.unit, label=req.label)
        return {"ok": True}

    @app.post("/api/control")
    def api_control(req: ControlRequest) -> dict[str, object]:
        if req.clear_overlay:
            runtime.clear_overlay()
        if req.page_id is not None:
            try:
                runtime.set_page(req.page_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        if req.brightness is not None:
            runtime.set_brightness(req.brightness)
        if req.power is not None:
            runtime.set_power(req.power)
        if req.auto_rotate is not None:
            runtime.state.auto_rotate = req.auto_rotate
        if req.chart_theme is not None:
            try:
                runtime.set_chart_theme(req.chart_theme)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return runtime.state.snapshot_status()

    # Silent GET endpoints for Elgato Stream Deck native Website (openInBrowser=false) actions
    @app.get("/api/sd/page/{page_id}")
    def sd_page(page_id: str, a: str = "desk_home", b: str = "event_feed") -> dict[str, object]:
        if page_id == "next":
            active = runtime.next_page()
        elif page_id == "toggle":
            try:
                active = runtime.toggle_page(a, b)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            return {
                "ok": True,
                "active_page_id": active,
                "media_auto_suppressed": runtime.state.media_auto_suppressed,
            }
        else:
            try:
                active = runtime.set_page(page_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True, "active_page_id": active}

    @app.get("/api/sd/power/{action}")
    def sd_power(action: str) -> dict[str, object]:
        act = action.strip().lower()
        if act == "on":
            on = runtime.set_power(True)
        elif act == "off":
            on = runtime.set_power(False)
        elif act == "toggle":
            on = runtime.set_power(not runtime.state.screen_on)
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported power action: {action}")
        return {"ok": True, "screen_on": on}

    @app.get("/api/sd/brightness/{level}")
    def sd_brightness(level: str) -> dict[str, object]:
        lv = level.strip().lower()
        if lv == "up":
            val = runtime.set_brightness(min(100, runtime.state.brightness + 15))
        elif lv == "down":
            val = runtime.set_brightness(max(5, runtime.state.brightness - 15))
        else:
            try:
                num = int(lv)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid brightness level: {level}") from exc
            if not 0 <= num <= 100:
                raise HTTPException(status_code=400, detail=f"Brightness out of range 0..100: {num}")
            val = runtime.set_brightness(num)
        return {"ok": True, "brightness": val}

    @app.get("/api/sd/overlay/clear")
    def sd_clear_overlay() -> dict[str, bool]:
        runtime.clear_overlay()
        return {"ok": True}

    @app.get("/api/sd/chart_theme/{mode}")
    def sd_chart_theme(mode: str) -> dict[str, object]:
        m = mode.strip().lower()
        if m == "toggle":
            active = runtime.toggle_chart_theme(show_feedback=True)
            return {"ok": True, "chart_theme": active}
        try:
            active = runtime.set_chart_theme(m)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "chart_theme": active}

    @app.get("/api/sd/notify")
    def sd_notify(
        title: str = "Stream Deck",
        body: str = "",
        level: str = "info",
        duration_sec: float = 10.0,
    ) -> dict[str, bool]:
        runtime.show_notice(
            title=title,
            body=body,
            level=level,
            duration_sec=max(1.0, min(300.0, float(duration_sec))),
        )
        return {"ok": True}

    @app.get("/api/sd/card/status")
    def sd_card_status() -> dict[str, bool]:
        st = runtime.state.snapshot_status()
        sys_info = st.get("system", {})
        sensors = st.get("sensors", {})
        items = [
            CardItem(label="Mac CPU", value=str(sys_info.get("cpu_percent", "--")), unit="%"),
            CardItem(label="Mac 内存", value=str(sys_info.get("mem_percent", "--")), unit="%"),
            CardItem(
                label="PC1 负载",
                value=f"{sensors.get('pc1_cpu', '--')}/{sensors.get('pc1_gpu', '--')}",
                unit="%",
            ),
            CardItem(
                label="室外天气",
                value=f"{sensors.get('weather_temp', '--')}° {sensors.get('weather_desc', '--')}",
                unit="",
            ),
            CardItem(label="儿童房", value=str(sensors.get("kids_temp", "--")), unit="°C"),
            CardItem(label="弱电箱", value=str(sensors.get("rack_temp", "--")), unit="°C"),
        ]
        runtime.show_card(
            title="桌面状态速览",
            items=items,
            footer="Triggered by Stream Deck",
            duration_sec=12.0,
        )
        return {"ok": True}

    @app.post("/api/chart/ha")
    def api_chart_ha(req: HaChartRequest) -> dict[str, object]:
        try:
            return runtime.show_ha_history_chart(
                title=req.title,
                series_specs=[s.model_dump() for s in req.series],
                hours=req.hours,
                duration_sec=req.duration_sec,
                status_entity_id=req.status_entity_id,
                status_label=req.status_label,
                status_entity_id2=req.status_entity_id2,
                status_label2=req.status_label2,
                toggle=req.toggle,
                chart_key=req.chart_key,
                theme=req.theme,
                async_fetch=False,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sd/chart/ha")
    def sd_chart_ha(
        entity_id: str,
        entity_id2: str = "",
        entity_id3: str = "",
        title: str = "传感器趋势",
        label1: str = "数值1",
        unit1: str = "",
        color1: str = "#FBBF24",
        decimals1: int = 1,
        label2: str = "数值2",
        unit2: str = "",
        color2: str = "#38BDF8",
        decimals2: int = 0,
        label3: str = "数值3",
        unit3: str = "",
        color3: str = "#34D399",
        decimals3: int = 1,
        hours: float = 24.0,
        duration_sec: float = 30.0,
        status_entity_id: str = "",
        status_label: str = "",
        status_entity_id2: str = "",
        status_label2: str = "",
        toggle: bool = True,
        chart_key: str = "",
        theme: str = "",
    ) -> dict[str, object]:
        specs: list[dict[str, object]] = [
            {
                "entity_id": entity_id,
                "label": label1,
                "unit": unit1,
                "color": color1,
                "decimals": decimals1,
            }
        ]
        if entity_id2.strip():
            specs.append(
                {
                    "entity_id": entity_id2,
                    "label": label2,
                    "unit": unit2,
                    "color": color2,
                    "decimals": decimals2,
                }
            )
        if entity_id3.strip():
            specs.append(
                {
                    "entity_id": entity_id3,
                    "label": label3,
                    "unit": unit3,
                    "color": color3,
                    "decimals": decimals3,
                }
            )
        try:
            return runtime.show_ha_history_chart(
                title=title,
                series_specs=specs,
                hours=hours,
                duration_sec=duration_sec,
                status_entity_id=status_entity_id or None,
                status_label=status_label,
                status_entity_id2=status_entity_id2 or None,
                status_label2=status_label2,
                toggle=toggle,
                chart_key=chart_key or None,
                theme=theme,
                async_fetch=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/camera/ha")
    def api_camera_ha(req: HaCameraRequest) -> dict[str, object]:
        try:
            return runtime.show_ha_camera_snapshot(
                entity_id=req.entity_id,
                caption=req.caption,
                duration_sec=req.duration_sec,
                toggle=req.toggle,
                overlay_key=req.overlay_key,
                async_fetch=False,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sd/camera/ha")
    def sd_camera_ha(
        entity_id: str,
        caption: str = "门前画面",
        duration_sec: float = 20.0,
        toggle: bool = True,
        overlay_key: str = "",
    ) -> dict[str, object]:
        try:
            return runtime.show_ha_camera_snapshot(
                entity_id=entity_id,
                caption=caption,
                duration_sec=duration_sec,
                toggle=toggle,
                overlay_key=overlay_key or None,
                async_fetch=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sd/ai/trends")
    def sd_ai_trends(
        duration_sec: float = 30.0,
        toggle: bool = True,
    ) -> dict[str, object]:
        return runtime.show_ai_trends(duration_sec=duration_sec, toggle=toggle)

    @app.get("/api/sd/ai/cycle")
    def sd_ai_cycle(duration_sec: float = 30.0) -> dict[str, object]:
        return runtime.cycle_ai_view(duration_sec=duration_sec)

    # Mount Streamable HTTP MCP server at /mcp (aligned with Stream Deck MCP http://127.0.0.1:29001/mcp)
    app.mount("/", mcp_subapp)
    return app
