# 屏幕刷新效率与息屏变黑提速实施文档（PR Spec）

> **目标 PR 分支建议**：`feat/refresh-optimization`（基于 `main` 切出）  
> **适用硬件**：Turing Smart Screen 3.5 寸（`VID=0x1A86`, `PID=0x5722`, `Serial=USB35INCHIPSV2`, `480×320 RGB565 LE`）  
> **制定依据**：2026-12-14 Mac mini 真机 USB Bulk 基准压测实测数据与肉眼花屏排查结论（无错位花屏）
> **当前运行时注记**：为保障监控器 USB Hub 热插拔稳定性，[src/turing_screen/driver.py](../src/turing_screen/driver.py) 目前已将 USB Bulk 默认分块与等待回退为保守值（`4096 B`、`10ms`），并通过 `display.to_black_patch`（设置页「息屏硬件快清」，默认 `true` 使用 `TO_BLACK + 160×320` 快速清屏，关闭时退回保守整帧黑图）提供一键切换。

---

## 1. 实测基准数据与瓶颈结论

### 1.1 瓶颈拆解（`480×320` 全屏 `307,200 B`）

| 环节 | 实测耗时 | 占比 | 代码位置 |
| :--- | :---: | :---: | :--- |
| `DirtyRectTracker.diff()` | `~0.7 ms` | `<0.1%` | [src/turing_screen/framebuffer.py](../src/turing_screen/framebuffer.py) |
| `image_to_rgb565_le()` | `~10.9 ms` | `~0.6%` | [src/turing_screen/protocol.py](../src/turing_screen/protocol.py) |
| `header_delay + post_bitmap_delay` | `20 ms / 矩形` | `~1% ~ 20%` | [src/turing_screen/driver.py](../src/turing_screen/driver.py) |
| **USB Bulk 写入 + MCU 刷 LCD 显存** | **`~1,880 ms`** | **`~98%`** | 单片机通过 USB NAK 流控在 **~157 KB/s** |

### 1.2 真机 4 组压测数据汇总

1. **USB Bulk 分块大小扫描**（`cmd=197`, `header=10ms, post=10ms`, `307,200 B`, 各 3 次）：
   - `4096 B`（现值）：avg **`1926.1 ms`** (`155.8 KB/s`)
   - `16384 B`：avg **`1917.5 ms`** (`156.5 KB/s`)
   - **`65536 B`**：avg **`1915.1 ms`** (`156.6 KB/s`)
   - `307200 B`（整包）：avg **`1912.0 ms`** (`156.9 KB/s`)
   - 结论：全屏硬极限在 `~1.9s`；选用 `65536 B`（1024 个 64B 包，只需 5 次 `libusb` 调用）兼顾吞吐与超时稳定性。

2. **指令 `197 (DISPLAY_BITMAP)` vs `198 (DISPLAY_BITMAP_FAST)`**：
   - `197`：正常（全屏 `1919.7 ms`，8 矩形 `830.1 ms`）。
   - `198`：全屏与 8 矩形均立即报错 `USBError(32, 'Pipe error')`（端点 STALL，需 `clear_halt` 恢复）。
   - **禁止事项**：`USB35INCHIPSV2` 固件不兼容 `198`，严禁切换到 `198`。

3. **`(header_delay, post_bitmap_delay)` 下限扫频**（`cmd=197`, `chunk=65536 B`, 肉眼确认无 29px 错位与花屏）：
   - `(10.0, 10.0) ms`（现值）：全屏 `1916.0 ms` ｜ 8 矩形 `100 KB` = **`831.8 ms`**
   - `(5.0, 5.0) ms`：全屏 `1902.2 ms` ｜ 8 矩形 `100 KB` = **`730.6 ms`**（`-101.2 ms`）
   - **`(2.0, 2.0) ms`**：全屏 `1890.7 ms` ｜ 8 矩形 `100 KB` = **`673.3 ms`**（`-158.5 ms / -19%`）
   - `(1.0, 1.0) ms`：全屏 `1893.1 ms` ｜ 8 矩形 `100 KB` = **`652.5 ms`**（`-179.3 ms`）
   - `(0.0, 0.0) ms`：全屏 `1891.0 ms` ｜ 8 矩形 `100 KB` = **`632.4 ms`**（`-199.3 ms / -24%`）
   - 结论：USB Bulk 下单独写 6B header 已保证独立 USB 短包边界，取 **`usb` 模式默认 `(header=2ms, post=1ms)`** 保留安全余量并消减约 85% 间隔开销。

4. **真实 AI HUD `A1 → A2` 切页实测（底部含 `#EF4444` 红色迷你音乐条）**：
   - 现值 `TuringScreen.present()`：变动 11 块 `68.8%` 面积触发 `>=60%` 阈值回退全屏 → **`1963.9 ms`**（`307,206 B`）。
   - 贪心合并为 `<= 4` 矩形 + `chunk=65536` + `(2ms, 2ms)`：**`1368.5 ms`**（`4 rects`, `214,552 B`, **实测提速 `-595 ms` / `-30.3%`**）。

### 1.3 不推荐/禁止改动项
- **禁止**启用 `Command.DISPLAY_BITMAP_FAST (198)`。
- **不推荐**用 Cython/Rust 重写 `image_to_rgb565_le()`（仅占 `10.9 ms`，收益 <0.6%，且会增加跨平台打包维护成本）。
- **禁止**触碰 SPI Flash 写指令（`162/164/180/194/195/201/212`）。

---

## 2. Phase 1（必做）：核心刷新优化（贪心脏矩形合并 + USB Bulk 参数调优）

### 2.1 [src/turing_screen/framebuffer.py](../src/turing_screen/framebuffer.py)
新增纯函数 `merge_dirty_rects`，保持现有 `DirtyRectTracker.diff()` 行为与返回不变（确保既有 `tests/test_framebuffer.py` 完全兼容）：

```python
def merge_dirty_rects(
    rects: list[DirtyRect],
    max_rects: int = 4,
) -> list[DirtyRect]:
    """Greedily merge pairs of dirty rects with minimal bounding-box area waste down to <= max_rects."""
```

- **实现要求**：
  - `max_rects <= 0` 抛出 `ValueError`；`len(rects) <= max_rects` 时返回排序后的副本（按 `(r.y, r.x)`）。
  - 循环每次枚举所有 `(i, j)` 对，计算合并包围盒面积 `union_area` 与浪费面积 `waste = union_area - (a.area + b.area)`，选取 `waste` 最小（若并列优先面积更小者）的一对合并为新 `DirtyRect`，直到 `len(cur) <= max_rects`。
  - 返回前按 `(r.y, r.x)` 排序。

### 2.2 [src/turing_screen/driver.py](../src/turing_screen/driver.py)
1. **增大 USB Bulk 分块**：
   - 将 `USB_BULK_CHUNK_SIZE` 从 `4096` 改为 **`65536`**（仍严格为 64 字节 USB Full-Speed Bulk 包的整数倍）。
2. **连接自愈（`clear_halt`）**：
   - 在 `_connect_usb_bulk()` 执行 `usb.util.claim_interface(dev, USB_CDC_DATA_INTERFACE)` 与解析 `out_ep` 之后，补充 best-effort：
     ```python
     try:
         dev.clear_halt(out_ep)
     except Exception:
         pass
     ```
     防止异常退出或上次端口 STALL 遗留导致后续写入直接 `Pipe error`。
3. **按传输方式区分默认延迟（`usb` vs `serial`）**：
   - 将 `__init__` 签名中 `header_delay` / `post_bitmap_delay` 调整为可选覆盖参数：
     ```python
     header_delay: float | None = None,
     post_bitmap_delay: float | None = None,
     ```
   - 新增常量：
     - `USB_DEFAULT_HEADER_DELAY = 0.002`（`2 ms`）
     - `USB_DEFAULT_POST_BITMAP_DELAY = 0.001`（`1 ms`）
     - `SERIAL_DEFAULT_HEADER_DELAY = 0.01`（`10 ms`）
     - `SERIAL_DEFAULT_POST_BITMAP_DELAY = 0.01`（`10 ms`）
   - 若调用方未显式传入 `header_delay` / `post_bitmap_delay`（即保持 `None`），在 `blit_region()` 中按当前 `self._active_transport == "usb"` 动态取 `2ms / 1ms`（串口模式保守保持 `10ms / 10ms`）；若调用方显式传入数值（如单测传 `header_delay=0.0, post_bitmap_delay=0.0`），严格以调用方传参为准。
4. **提高全屏回退阈值 + 接入贪心合并**：
   - `TuringScreen.__init__` 默认参数调整：
     - `full_frame_area_threshold: float = 0.85`（原 `0.60`）
     - `full_frame_rect_threshold: int = 12`（保持，但仅在合并前无限制或改为后置兜底判断）
     - 新增 `max_dirty_rects: int = 4`
   - 更新 `present()` 合并决策流程：
     ```python
     rects = self._tracker.diff(rgb, force_full=force_full)
     if not rects:
         ...
     if len(rects) > 1:
         total_area = expected_size[0] * expected_size[1]
         merged = merge_dirty_rects(rects, max_rects=self._max_dirty_rects)
         merged_area = sum(r.area for r in merged)
         # 若贪心合并后依然超过矩形上限，或合并后的总面积 >= 85%（或对比全帧不划算），退回单次全屏刷新
         if (
             len(merged) > self._full_frame_rect_threshold
             or (total_area > 0 and merged_area / total_area >= self._full_frame_area_threshold)
         ):
             rects = [DirtyRect(0, 0, expected_size[0], expected_size[1])]
         else:
             rects = merged
     ```
   - 保持 `blit_region()` 中 `encode_bitmap_header(..., fast=False)`（即 `197`）严格不变。

### 2.3 Phase 1 单测更新与补充
- [tests/test_framebuffer.py](../tests/test_framebuffer.py)：
  - 新增 `test_merge_dirty_rects_reduces_count_with_minimal_waste`：验证矩形数从 10+ 收敛到 `<=4`，完全覆盖原有全部脏区域且不会合并远距分离块成整屏。
- [tests/test_driver.py](../tests/test_driver.py)：
  - 更新 `test_usb_bulk_transport_isolated_header_and_4096_chunks`（可重命名为 `test_usb_bulk_transport_isolated_header_and_65536_chunks`）：改用 `256×256`（`131,072 B`）patch，断言写入分块长度为 `[6, 65536, 65536]`，并断言 `_connect_usb_bulk()` 调用过 `clear_halt`。
  - 新增 `test_usb_vs_serial_default_bitmap_delays`：验证未传参时 USB Bulk 解析为 `(0.002, 0.001)`、Serial 解析为 `(0.01, 0.01)`。
  - 更新/扩充 `test_present_coalesces_large_dirty_changes_into_single_full_frame`：
    - 场景 A：分散小块合并后面积 `< 85%` → 合并为 `<= 4` 块局部刷新，**不触发**全屏重刷。
    - 场景 B：大面积变化（合并面积 `>= 85%` 或显式传低阈值）→ 折叠为单次 `full_frame=True` 全屏刷新。

---

## 3. Phase 2（专项）：息屏变黑（`to_black`）提速方案

### 3.1 现状分析：通用优化对息屏变黑有多大影响？
当前息屏链路（[src/turing_screen/app.py](../src/turing_screen/app.py#L961-L973) `set_power(False)`）：
```python
self._screen.to_black()   # 内部调用 present(全黑 480x320, force_full=True) -> 发送 307,206 B
self._screen.screen_off() # 关背光
```
由于 `to_black()` 是 100% 全屏 `307,200 B` 写像素，仅靠 Phase 1（`64KB` + `2ms/1ms` delay）只能省掉 ~40 ms（从 `~1.93s` 变为 **`~1.89s`**），息屏时仍会等将近 2 秒才熄灭背光。

### 3.2 推荐方案 S1：先暗背光再清黑屏（体感 0 秒瞬间息屏，零风险）
- **改动文件**：[src/turing_screen/app.py](../src/turing_screen/app.py) `DisplayRuntime.set_power(False)`
- **原理**：在耗时 `1.89s` 的 `to_black()` 之前，先下发一条 6 字节指令 `set_brightness(0)`（`<10 ms` 把背光瞬间降到最暗），再在无光状态下把残影清黑并 `screen_off()`。唤醒分支已具备 `screen_on()` → `set_brightness(self.state.brightness)` → `render_once(..., force_full=True)`，无缝恢复亮度。
- **实现代码**：
  ```python
  else:
      self._screen.set_brightness(0)
      self._screen.to_black()
      self._screen.screen_off()
  ```
- **单测同步**：更新 [tests/test_sleep_macos.py](../tests/test_sleep_macos.py#L80-L99) 中 `test_sleep_clears_to_black_before_screen_off`，断言调用序列为 `["set_brightness", "to_black", "screen_off"]` 且 `set_brightness` 入参为 `0`。
- **体感收益**：用户点击休息/锁屏瞬间副屏即黑（`<15 ms`），彻底消除 2 秒延迟感。

### 3.3 进阶方案 S2（可选，真机快速校验后启用）：硬件局部清零 + 补刷 160px 黑条（耗时降为 1/3）
- **背景**（见 [driver.py](../src/turing_screen/driver.py#L398-L410) docstring）：固件原生 `Command.TO_BLACK (103)` 在横屏下能硬件瞬时清黑 `320×320` 区域，仅剩余的 `160×320` 区域需主机补刷全黑位图（`102,400 B`，按 `157 KB/s` 仅需 **`~640 ms`**，比全屏 `1.89s` 快 **3 倍**）。
- **实施前必做 10 秒真机确认**：
  - 在 `REVERSE_LANDSCAPE` 与 `LANDSCAPE` 两种方向下，单独发一次 `Command.TO_BLACK (103)`，肉眼确认未清黑的那一侧 `160×320` 是位于 `x = 320..479` 还是 `x = 0..159`。
  - 确认坐标后，可在 `TuringScreen.to_black()` 中实现：先发 `TO_BLACK (103)`（停 `20ms`）+ `blit_region(Image.new("RGB", (160, 320), (0, 0, 0)), x=<实测坐标>, y=0)` + `self._tracker.reset()`（竖屏则可直接一条 `TO_BLACK (103)`），并将 [tests/test_driver.py](../tests/test_driver.py) 中 `test_to_black_blits_full_landscape_black_frame` 同步更新为校验该组合帧。
- **推荐策略**：**S1 必做**（瞬间黑屏，零风险），**S2 按需叠加**（缩短主机息屏流程在睡眠回调里的阻塞时长，从 `~1.9s` 降到 `~0.65s`）。

---

## 4. Phase 3（可选增强）：Stream Deck 连按最新帧覆盖

- **痛点**：用户快速连按 `AI 轮切`（如连续按两次切到主屏/音乐页）时，第一次切页会在 USB 锁里阻塞 `~1.4–1.9s`，第二次请求只能排队串行执行（合计 `~3–3.8s`）。
- **优化方向**（`src/turing_screen/app.py`）：
  - 若把硬件推送改为单线程 Latest-Slot（`render_once` 只更新最新目标帧并唤醒后台 presenter 线程，或允许中断/跳过等待中的中间渲染请求），Stream Deck HTTP 路由在内存渲染完成（`~20ms`）即可返回，USB 发送侧自动丢弃中间过期帧，始终只刷最后一次按键的画面。
  - **注意**：需同步确保 `last_present` 状态更新与现有 `test_preview_api.py` / `test_ai_context.py` 的同步断言兼容（单测默认 `enable_hardware=False`，可保持无硬件时纯内存同步渲染）。

---

## 5. 改动文件清单与验收标准

### 5.1 改动文件清单
| 文件 | 改动类型 | 内容 |
| :--- | :--- | :--- |
| `src/turing_screen/framebuffer.py` | 修改 | 新增 `merge_dirty_rects(rects, max_rects=4)` |
| `src/turing_screen/driver.py` | 修改 | `USB_BULK_CHUNK_SIZE=65536`、`clear_halt`、`usb` 默认 `(2ms, 1ms)`、接合并与 `0.85` 全屏阈值 |
| `src/turing_screen/app.py` | 修改 | `set_power(False)` 增加 `set_brightness(0)` 前置瞬黑（S1） |
| `tests/test_framebuffer.py` | 修改 | 补充 `merge_dirty_rects` 单测 |
| `tests/test_driver.py` | 修改 | 更新 64KB chunking/threshold 用例并新增 USB 默认延迟测试 |
| `tests/test_sleep_macos.py` | 修改 | 更新息屏调用序列断言 `["set_brightness", "to_black", "screen_off"]` |

### 5.2 验收标准
- [ ] `.venv/bin/pytest -q` 全量测试通过（无跳过或放宽断言）。
- [ ] 部署到真机 `/Applications/Turing Screen.app`（`bash scripts/install_macos_app.sh`）并重启后：
  - `/api/status` 返回 `hardware_connected: true`。
  - 触发 AI HUD `A1 ↔ A2` 或同带迷你音乐条页面切换时，`last_present.full_frame == false`、`last_present.rects <= 4`、`last_present.elapsed_ms` 稳定在 `~1,350–1,450 ms`（相比优化前 `1.96s` 缩短约 `500–600 ms`），真机肉眼无 29px 错位与花屏。
  - 手动或系统睡眠触发息屏时，肉眼 `<50 ms` 瞬间全黑，唤醒后正常亮屏并全帧恢复。
