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

## Git 流程约定

- **新功能一律走分支 + PR**：从 `main` 切 feature 分支开发，完成后开 PR 到 `main` 审查合并，不直接 push `main`。
- 例外：纯文档/杂务类小改动（docs、chore）允许直接提交 `main`。
