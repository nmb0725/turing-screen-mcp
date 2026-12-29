# AGENTS.md

## 开发分工约定（Windows / macOS）

- **Windows（AGY）只写代码**：项目目录通过 SMB 网络共享访问，Windows 路径为 `G:\turing-screen-mcp`（等价于 `\\192.168.31.13\git\turing-screen-mcp`）。
- Windows 端**不要**创建/使用虚拟环境，**不要**安装依赖，**不要**运行测试、自检、预览或真机脚本；只编辑源码与文档，修改完成后 `git add/commit/push` 到 `main`。
- **macOS 端负责验证**：所有测试、环境安装、硬件自检、预览与真机调试都在 Mac 上执行（项目路径 `/Users/jiang/Documents/git/turing-screen-mcp`）：
  - `pytest -v`
  - `python scripts/selftest.py`
  - `python scripts/run_preview.py`
- 共享目录中已存在 macOS 的 `.venv/`，Windows 端不要改动或删除它；如需在 Windows 运行代码请先与维护者确认，不要自行在共享目录创建 `.venv`。
- 换行符由 `.gitattributes` 锁定为 LF（`* text=auto eol=lf`）；Windows 端编辑时保持 LF，不要把脚本或代码改成 CRLF。
- 大依赖/构建目录由 `.gitignore` 排除（`build/`、`node_modules/`、`Pods/`、`.venv/` 等）；不要在共享目录内生成或索引这类目录，以免跨网扫描卡顿。
- **macOS App 重启与麦克风 TCC 权限**：仅在修改 `deploy/macos/TuringScreenApp.swift` 或 `Info.plist` 时才重跑 `scripts/install_macos_app.sh`（ad-hoc 重签会使 macOS 撤销麦克风权限，导致 Stream Deck HA 语音 / Mac 话筒失效）；日常修改 Python / 前端代码只需退出并重开 App（`osascript -e 'tell application "Turing Screen" to quit'`，等待 `run_preview.py` 退出后 `open -a "/Applications/Turing Screen.app"`）。
- **语音模块隔离边界**：Stream Deck / 3.5 寸小屏语音（`HaVoiceService`、`/api/sd/voice/*`、`/ipad`）走 Mac 本机 `ffmpeg` + `afplay`，与 `/desk` 浏览器中控台语音（`DeskVoiceBridge`、`/api/desk/voice/*`、纯 Web Audio ES5 `voice.js`）完全解耦，不要将 iOS/Safari 兼容逻辑耦合进 `HaVoiceService`。

## Git 流程约定

- **所有改动（含新功能）直接提交并 push 到 `main`**，不切分支、不开 PR。
- 提交前确保 macOS 端验证通过（`pytest` 等）。
