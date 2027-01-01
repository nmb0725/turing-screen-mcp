"""Standalone HTML/CSS/JS renderer for the categorized /settings console."""

from __future__ import annotations

import json
from typing import Any


def _safe_json_for_script(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")


_SETTINGS_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <title>Turing 3.5" · 设置</title>
  <style>
    :root {
      color-scheme: dark;
      --canvas: #0D111C;
      --paper: #151B2B;
      --field: #101626;
      --line: #26324E;
      --divider: #1D273E;
      --ink: #F8FAFC;
      --secondary: #CBD5E1;
      --muted: #94A3B8;
      --accent: #38BDF8;
      --on-accent: #0D111C;
      --selected: #163248;
      --control-border: #64748B;
      --ok: #34D399;
      --ok-bg: #10352F;
      --warn: #FBBF24;
      --warn-bg: #3A2C17;
      --error: #FCA5A5;
      --error-bg: #411F2A;
      --neutral: #CBD5E1;
      --neutral-bg: #24304A;
      --bar-h: 72px;
    }
    * { box-sizing: border-box; }
    html, body { margin: 0; padding: 0; background: var(--canvas); color: var(--ink); }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      font-size: 14px;
      line-height: 1.45;
      padding: 20px 24px calc(var(--bar-h) + 28px + env(safe-area-inset-bottom));
    }
    .sr-only {
      position: absolute;
      width: 1px;
      height: 1px;
      overflow: hidden;
      clip: rect(0, 0, 0, 0);
      white-space: nowrap;
      border: 0;
    }
    .shell {
      width: 100%;
      max-width: 1120px;
      margin: 0 auto;
    }
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 20px;
      flex-wrap: wrap;
    }
    .title-group {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }
    h1 {
      margin: 0;
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.01em;
      color: var(--ink);
    }
    .status-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 12px;
      font-weight: 600;
      padding: 3px 10px;
      border-radius: 999px;
      color: var(--ok);
      background: var(--ok-bg);
      border: 1px solid rgba(52, 211, 153, 0.35);
      white-space: nowrap;
    }
    .status-pill.dirty {
      color: var(--warn);
      background: var(--warn-bg);
      border-color: rgba(251, 191, 36, 0.4);
    }
    .status-pill.error {
      color: var(--error);
      background: var(--error-bg);
      border-color: rgba(252, 165, 165, 0.45);
    }
    .nav-links {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .nav-pill {
      color: var(--secondary);
      text-decoration: none;
      font-size: 13px;
      font-weight: 600;
      background: var(--paper);
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 6px 13px;
      white-space: nowrap;
      transition: background .15s, border-color .15s, color .15s, opacity .15s;
    }
    .nav-pill:hover { background: var(--selected); border-color: var(--accent); color: var(--ink); }
    .nav-pill.dimmed { opacity: 0.42; pointer-events: none; }

    .layout {
      display: grid;
      grid-template-columns: 208px minmax(0, 1fr);
      gap: 24px;
      align-items: start;
    }
    .sidebar {
      position: sticky;
      top: 16px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .cat-btn {
      width: 100%;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 12px 10px 14px;
      border-radius: 10px;
      border: 1px solid transparent;
      border-left: 3px solid transparent;
      background: transparent;
      color: var(--secondary);
      font-size: 14px;
      font-weight: 500;
      font-family: inherit;
      text-align: left;
      cursor: pointer;
      min-height: 42px;
      transition: background .15s, color .15s, border-color .15s;
    }
    .cat-btn:hover { background: rgba(22, 50, 72, 0.48); color: var(--ink); }
    .cat-btn[aria-current="page"] {
      background: var(--selected);
      border-left-color: var(--accent);
      color: var(--ink);
      font-weight: 600;
    }
    .cat-meta { display: inline-flex; align-items: center; gap: 6px; flex: 0 0 auto; }
    .cat-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--warn);
      display: none;
    }
    .cat-badge {
      font-size: 11px;
      font-weight: 700;
      font-variant-numeric: tabular-nums;
      padding: 1px 6px;
      border-radius: 999px;
      background: var(--warn-bg);
      color: var(--warn);
      display: none;
    }
    .cat-badge.err {
      background: var(--error-bg);
      color: var(--error);
    }
    .cat-btn.has-dirty .cat-dot,
    .cat-btn.has-dirty .cat-badge:not(.err) { display: inline-flex; }
    .cat-btn.has-error .cat-badge.err { display: inline-flex; }
    .cat-btn.has-error .cat-dot { display: none; }
    [hidden] { display: none !important; }

    .mobile-cat-bar {
      display: none;
      position: sticky;
      top: 0;
      z-index: 20;
      background: var(--canvas);
      padding: 8px 0 12px;
      margin-bottom: 4px;
    }
    .mobile-cat-select {
      width: 100%;
      min-height: 44px;
      background: var(--paper);
      color: var(--ink);
      border: 1px solid var(--control-border);
      border-radius: 10px;
      padding: 8px 12px;
      font-size: 16px;
      font-weight: 600;
      font-family: inherit;
    }

    .content { min-width: 0; }
    .panel {
      background: var(--paper);
      border: 1px solid var(--line);
      border-radius: 14px;
      padding: 20px;
    }
    .panel-head {
      margin-bottom: 16px;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--divider);
    }
    .panel-title {
      margin: 0;
      font-size: 18px;
      font-weight: 700;
      color: var(--ink);
    }
    .panel-desc {
      margin: 4px 0 0;
      font-size: 13px;
      color: var(--muted);
    }
    .group + .group {
      margin-top: 22px;
      padding-top: 18px;
      border-top: 1px solid var(--divider);
    }
    .group-title {
      margin: 0 0 6px;
      font-size: 16px;
      font-weight: 600;
      color: var(--ink);
    }
    .row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      min-height: 64px;
      padding: 12px 0;
    }
    .row + .row { border-top: 1px solid var(--divider); }
    .row.sub-row {
      padding-left: 20px;
      position: relative;
    }
    .row.sub-row::before {
      content: "";
      position: absolute;
      left: 6px;
      top: 14px;
      bottom: 14px;
      width: 2px;
      border-radius: 2px;
      background: var(--line);
    }
    .row-info { min-width: 0; flex: 1; }
    .row-title {
      font-size: 15px;
      font-weight: 500;
      color: var(--ink);
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .row-desc {
      margin-top: 3px;
      font-size: 13px;
      color: var(--muted);
      line-height: 1.45;
    }
    .row-err {
      margin-top: 4px;
      font-size: 12.5px;
      color: var(--error);
      display: none;
    }
    .row.has-error .row-err { display: block; }
    .row-controls {
      display: flex;
      align-items: center;
      gap: 10px;
      flex: 0 0 auto;
      flex-wrap: wrap;
      justify-content: flex-end;
    }
    .row-controls.grow { flex: 0 1 320px; }

    .badge {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-size: 12px;
      font-weight: 600;
      line-height: 1.2;
      padding: 3px 8px;
      border-radius: 999px;
      white-space: nowrap;
      font-variant-numeric: tabular-nums;
    }
    .badge.ok { color: var(--ok); background: var(--ok-bg); }
    .badge.warn { color: var(--warn); background: var(--warn-bg); }
    .badge.error { color: var(--error); background: var(--error-bg); }
    .badge.neutral { color: var(--neutral); background: var(--neutral-bg); }
    .badge.source { color: var(--accent); background: var(--selected); }

    .input-box, .select-box, .text-box {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      height: 38px;
      background: var(--field);
      border: 1px solid var(--control-border);
      border-radius: 8px;
      padding: 0 10px;
      color: var(--muted);
      font-size: 13px;
      transition: border-color .15s, opacity .15s;
    }
    .input-box { min-width: 96px; max-width: 128px; justify-content: space-between; }
    .input-box input {
      width: 64px;
      border: 0;
      outline: 0;
      background: transparent;
      color: var(--ink);
      font-size: 14px;
      font-weight: 600;
      font-family: inherit;
      font-variant-numeric: tabular-nums;
      text-align: right;
      padding: 0;
      -moz-appearance: textfield;
      appearance: textfield;
    }
    .input-box input::-webkit-outer-spin-button,
    .input-box input::-webkit-inner-spin-button { -webkit-appearance: none; margin: 0; }
    .text-box { width: 100%; max-width: 320px; }
    .text-box input {
      width: 100%;
      border: 0;
      outline: 0;
      background: transparent;
      color: var(--ink);
      font-size: 14px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      padding: 0;
    }
    .select-box select {
      border: 0;
      outline: 0;
      background: transparent;
      color: var(--ink);
      font-size: 13.5px;
      font-weight: 500;
      font-family: inherit;
      cursor: pointer;
      min-width: 112px;
    }
    .select-box.wide { width: 220px; }
    .select-box.wide select { width: 100%; }
    .select-box select option { background: var(--paper); color: var(--ink); }
    .input-box.disabled, .select-box.disabled, .text-box.disabled {
      opacity: 0.55;
      border-color: var(--line);
    }
    .input-box.disabled input, .select-box.disabled select, .text-box.disabled input {
      color: var(--secondary);
    }
    .input-box.invalid, .select-box.invalid, .text-box.invalid {
      border-color: var(--error);
    }
    .input-prefix { font-size: 12px; color: var(--muted); white-space: nowrap; }
    .input-unit { font-size: 12px; color: var(--muted); white-space: nowrap; }

    .range-wrap {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .range-wrap input[type="range"] {
      width: 160px;
      accent-color: var(--accent);
      cursor: pointer;
    }
    .range-val {
      min-width: 44px;
      text-align: right;
      font-size: 14px;
      font-weight: 700;
      color: var(--ink);
      font-variant-numeric: tabular-nums;
    }

    .switch {
      position: relative;
      display: inline-flex;
      align-items: center;
      width: 44px;
      height: 24px;
      flex: 0 0 auto;
      cursor: pointer;
    }
    .switch.disabled { opacity: 0.5; cursor: not-allowed; }
    .switch input {
      position: absolute;
      inset: 0;
      opacity: 0;
      width: 100%;
      height: 100%;
      margin: 0;
      cursor: pointer;
    }
    .switch.disabled input { cursor: not-allowed; }
    .track {
      position: absolute;
      inset: 0;
      border-radius: 999px;
      background: #334155;
      border: 1px solid var(--control-border);
      transition: background .15s, border-color .15s;
    }
    .thumb {
      position: absolute;
      top: 2px;
      left: 2px;
      width: 18px;
      height: 18px;
      border-radius: 50%;
      background: #F8FAFC;
      transition: transform .15s, background .15s;
    }
    .switch input:checked + .track {
      background: var(--accent);
      border-color: var(--accent);
    }
    .switch input:checked + .track .thumb {
      transform: translateX(20px);
      background: var(--on-accent);
    }

    :focus-visible {
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }
    .input-box:focus-within, .select-box:focus-within, .text-box:focus-within {
      outline: 2px solid var(--accent);
      outline-offset: 2px;
      border-color: var(--accent);
    }
    .input-box input:focus-visible, .select-box select:focus-visible, .text-box input:focus-visible {
      outline: none;
    }

    .plugin-list { display: flex; flex-direction: column; gap: 12px; }
    .plugin-card {
      background: var(--field);
      border: 1px solid var(--line);
      border-radius: 12px;
      overflow: hidden;
    }
    .plugin-card.expanded { border-color: rgba(56, 189, 248, 0.55); }
    .plugin-card.has-error { border-color: var(--error); }
    .plugin-summary {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 14px 16px;
      min-height: 68px;
    }
    .plugin-toggle-btn {
      flex: 1;
      min-width: 0;
      display: flex;
      align-items: center;
      gap: 12px;
      border: 0;
      background: transparent;
      color: inherit;
      padding: 0;
      text-align: left;
      font-family: inherit;
      cursor: pointer;
    }
    .plugin-toggle-btn.static { cursor: default; }
    .plugin-chevron {
      width: 20px;
      color: var(--muted);
      font-size: 14px;
      flex: 0 0 auto;
      transition: transform .15s;
      text-align: center;
    }
    .plugin-card.expanded .plugin-chevron { transform: rotate(90deg); color: var(--accent); }
    .plugin-head-info { min-width: 0; flex: 1; }
    .plugin-title-line {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .plugin-name { font-size: 15.5px; font-weight: 600; color: var(--ink); }
    .plugin-desc { margin-top: 3px; font-size: 13px; color: var(--muted); }
    .plugin-actions {
      display: flex;
      align-items: center;
      gap: 10px;
      flex: 0 0 auto;
    }
    .plugin-body {
      border-top: 1px solid var(--divider);
      padding: 14px 16px 16px;
      background: var(--paper);
    }
    .plugin-status-strip {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--divider);
    }
    .status-left {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 13px;
      color: var(--secondary);
    }
    .status-last {
      font-size: 12.5px;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
    }
    .plugin-notice {
      margin-top: 12px;
      padding: 10px 12px;
      border-radius: 8px;
      font-size: 13px;
      line-height: 1.45;
      border: 1px solid transparent;
    }
    .plugin-notice.warn {
      color: var(--warn);
      background: var(--warn-bg);
      border-color: rgba(251, 191, 36, 0.35);
    }
    .plugin-notice.error {
      color: var(--error);
      background: var(--error-bg);
      border-color: rgba(252, 165, 165, 0.4);
    }
    .plugin-notice.info {
      color: var(--secondary);
      background: var(--field);
      border-color: var(--line);
    }
    .plugin-sources-group {
      margin-top: 10px;
      padding-top: 8px;
      border-top: 1px solid var(--divider);
    }
    .plugin-subhead {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 13.5px;
      font-weight: 600;
      color: var(--secondary);
      margin-bottom: 2px;
    }
    .plugin-adv {
      margin-top: 10px;
      border-top: 1px solid var(--divider);
      padding-top: 10px;
    }
    .plugin-adv summary {
      list-style: none;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 13.5px;
      font-weight: 600;
      color: var(--secondary);
      min-height: 36px;
      user-select: none;
    }
    .plugin-adv summary::-webkit-details-marker { display: none; }
    .adv-arrow {
      display: inline-block;
      transition: transform .15s;
      color: var(--muted);
    }
    .plugin-adv[open] .adv-arrow { transform: rotate(90deg); color: var(--accent); }
    .pair-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
    }
    .pair-grid .input-box { max-width: none; width: 100%; }

    .save-bar {
      position: fixed;
      left: 0;
      right: 0;
      bottom: 0;
      z-index: 30;
      background: rgba(13, 17, 28, 0.94);
      backdrop-filter: blur(8px);
      border-top: 1px solid var(--line);
      padding: 12px 24px calc(12px + env(safe-area-inset-bottom));
    }
    .save-bar-inner {
      max-width: 1120px;
      margin: 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .bar-hint { font-size: 13px; color: var(--muted); }
    .bar-hint.dirty { color: var(--secondary); }
    .bar-hint-short { display: none; }
    .bar-actions { display: flex; align-items: center; gap: 10px; }
    button.btn {
      min-height: 38px;
      padding: 7px 16px;
      border-radius: 8px;
      font-size: 13.5px;
      font-weight: 600;
      font-family: inherit;
      cursor: pointer;
      border: 1px solid var(--line);
      background: var(--paper);
      color: var(--secondary);
      transition: background .15s, border-color .15s, color .15s, opacity .15s;
      white-space: nowrap;
    }
    button.btn:hover:not(:disabled) { background: var(--selected); border-color: var(--accent); color: var(--ink); }
    button.btn.primary {
      background: var(--accent);
      border-color: var(--accent);
      color: var(--on-accent);
    }
    button.btn.primary:hover:not(:disabled) { background: #7DD3FC; border-color: #7DD3FC; color: var(--on-accent); }
    button.btn:disabled { opacity: 0.45; cursor: not-allowed; }

    .toast {
      position: fixed;
      left: 50%;
      bottom: calc(var(--bar-h) + 14px + env(safe-area-inset-bottom));
      transform: translateX(-50%);
      z-index: 40;
      background: var(--paper);
      border: 1px solid var(--accent);
      color: var(--ink);
      padding: 10px 16px;
      border-radius: 10px;
      font-size: 13px;
      max-width: min(92vw, 520px);
      text-align: center;
      opacity: 0;
      pointer-events: none;
      transition: opacity .18s;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
    }
    .toast.show { opacity: 1; }
    .toast.error { border-color: var(--error); color: var(--error); }

    @media (max-width: 900px) {
      .layout { grid-template-columns: 1fr; gap: 14px; }
      .sidebar {
        position: static;
        flex-direction: row;
        flex-wrap: wrap;
        gap: 6px;
      }
      .cat-btn {
        width: auto;
        border-left: 1px solid var(--line);
        border-color: var(--line);
        background: var(--paper);
        padding: 8px 12px;
      }
      .cat-btn[aria-current="page"] {
        border-color: var(--accent);
        background: var(--selected);
      }
      .row { flex-wrap: wrap; }
    }

    @media (max-width: 640px) {
      body { padding: 14px 16px calc(var(--bar-h) + 28px + env(safe-area-inset-bottom)); }
      .sidebar { display: none; }
      .mobile-cat-bar { display: block; }
      .panel { padding: 14px; border-radius: 12px; }
      .row {
        flex-direction: column;
        align-items: stretch;
        gap: 10px;
        scroll-margin-top: 76px;
      }
      .row.has-switch {
        display: grid;
        grid-template-columns: minmax(0, 1fr) auto;
        align-items: center;
        column-gap: 12px;
        row-gap: 8px;
      }
      .row.has-switch .row-controls {
        grid-column: 1 / -1;
        justify-content: flex-start;
      }
      .row.has-switch .row-switch-slot {
        grid-column: 2;
        grid-row: 1;
        justify-self: end;
      }
      .row-controls { justify-content: flex-start; width: 100%; }
      .input-box, .select-box, .text-box { min-height: 44px; height: auto; max-width: none; width: 100%; }
      .input-box input, .select-box select, .text-box input { font-size: 16px; min-height: 42px; }
      .select-box.wide { width: 100%; }
      .range-wrap { width: 100%; }
      .range-wrap input[type="range"] { flex: 1; width: auto; min-height: 44px; }
      .switch { width: 48px; height: 28px; }
      .thumb { width: 22px; height: 22px; }
      .switch input:checked + .track .thumb { transform: translateX(20px); }
      .plugin-summary { padding: 12px 14px; }
      .plugin-toggle-btn { min-height: 44px; }
      .plugin-body { padding: 12px 14px 14px; }
      .pair-grid { width: 100%; grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .save-bar { padding: 10px 16px calc(10px + env(safe-area-inset-bottom)); }
      .bar-hint-full { display: none; }
      .bar-hint-short { display: inline; }
      button.btn { min-height: 44px; padding: 8px 14px; }
    }

    @media (max-width: 360px) {
      .pair-grid { grid-template-columns: 1fr; }
      .topbar { gap: 10px; }
      .nav-links { width: 100%; }
    }
  </style>
</head>
<body>
  <div class="shell">
    <header class="topbar">
      <div class="title-group">
        <h1>设置</h1>
        <span class="status-pill" id="status-pill">已同步</span>
      </div>
      <nav class="nav-links" aria-label="快捷入口" id="top-nav-links">
        <a class="nav-pill" href="/">← 预览</a>
        __PLUGIN_NAV_HTML__
        <a class="nav-pill" id="ipad-link" href="/ipad">iPad 副屏</a>
      </nav>
    </header>

    <div class="mobile-cat-bar">
      <label class="sr-only" for="mobile-cat-select">设置分类</label>
      <select class="mobile-cat-select" id="mobile-cat-select"></select>
    </div>

    <div class="layout">
      <nav class="sidebar" aria-label="设置分类" id="sidebar-nav"></nav>

      <main class="content">
        <form id="settings-form" novalidate>
          <!-- 自动联动 -->
          <section class="panel" id="panel-automation" data-cat="automation">
            <div class="panel-head">
              <h2 class="panel-title">自动联动</h2>
              <p class="panel-desc">控制音乐、摄像头、AI 任务执行期间的自动插屏与外设唤醒策略</p>
            </div>

            <div class="group">
              <h3 class="group-title">媒体与摄像头</h3>

              <div class="row has-switch" data-row="media_auto_switch">
                <div class="row-info">
                  <div class="row-title">音乐播放自动插屏</div>
                  <div class="row-desc">播歌自动切入，停播后按设定秒数退回主页</div>
                  <div class="row-err" id="err-media_return_delay_sec"></div>
                </div>
                <div class="row-controls">
                  <label class="input-box" id="field-media_return_delay_sec">
                    <input type="number" id="opt-media_return_delay_sec" min="0" max="300" step="1" data-enable-by="media_auto_switch" aria-label="音乐停播返回延时" />
                    <span class="input-unit">秒</span>
                  </label>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-media_auto_switch" aria-label="音乐播放自动插屏" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>

              <div class="row has-switch" data-row="camera_auto_overlay">
                <div class="row-info">
                  <div class="row-title">摄像头自动插屏</div>
                  <div class="row-desc">收到 HA 推送时自动弹出抓拍画面</div>
                  <div class="row-err" id="err-camera_overlay_duration_sec"></div>
                </div>
                <div class="row-controls">
                  <label class="input-box" id="field-camera_overlay_duration_sec">
                    <input type="number" id="opt-camera_overlay_duration_sec" min="3" max="300" step="1" data-enable-by="camera_auto_overlay" aria-label="摄像头停留时长" />
                    <span class="input-unit">秒</span>
                  </label>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-camera_auto_overlay" aria-label="摄像头自动插屏" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>
            </div>

            <div class="group">
              <h3 class="group-title">AI HUD</h3>

              <div class="row has-switch" data-row="ai_hud_auto_switch">
                <div class="row-info">
                  <div class="row-title">AI HUD 自动插屏（总开关）</div>
                  <div class="row-desc">允许 AGY / Codex / DSH 执行时接管主屏，任务结束后按设定秒数退回主页</div>
                  <div class="row-err" id="err-ai_hud_idle_return_sec"></div>
                </div>
                <div class="row-controls">
                  <label class="input-box" id="field-ai_hud_idle_return_sec">
                    <input type="number" id="opt-ai_hud_idle_return_sec" min="0" max="3600" step="5" data-enable-by="ai_hud_auto_switch" aria-label="AI HUD 空闲返回时长" />
                    <span class="input-unit">秒</span>
                  </label>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-ai_hud_auto_switch" aria-label="AI HUD 自动插屏" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>

              <div class="row sub-row has-switch" data-row="ai_hud_enabled">
                <div class="row-info">
                  <div class="row-title">AGY 会话监控（独立开关）</div>
                  <div class="row-desc">监控 Antigravity 会话状态，关闭后零采集且清空状态</div>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-ai_hud_enabled" aria-label="AGY 会话监控" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>

              <div class="row sub-row has-switch" data-row="codex_hud_enabled">
                <div class="row-info">
                  <div class="row-title">Codex 会话监控（独立开关）</div>
                  <div class="row-desc">增量读取 ~/.codex/sessions，关闭后零扫描且清空状态</div>
                </div>
                <div class="row-controls">
                  <label class="select-box" id="field-codex_hud_bot_mode" title="Bot 会话显示策略">
                    <select id="opt-codex_hud_bot_mode" data-enable-by="codex_hud_enabled" aria-label="Codex Bot 策略">
                      <option value="deprioritize">Bot 降权</option>
                      <option value="ignore">忽略全部 Bot</option>
                      <option value="include">显示全部 Bot</option>
                    </select>
                  </label>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-codex_hud_enabled" aria-label="Codex 会话监控" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>

              <div class="row sub-row has-switch" data-row="dsh_hud_enabled">
                <div class="row-info">
                  <div class="row-title">DSH 会话监控（独立开关）</div>
                  <div class="row-desc">独立读取 ~/.dsh/sessions，关闭后零后台扫描且清空状态</div>
                </div>
                <div class="row-controls">
                  <label class="select-box" id="field-dsh_hud_bot_mode" title="Bot 会话显示策略">
                    <select id="opt-dsh_hud_bot_mode" data-enable-by="dsh_hud_enabled" aria-label="DSH Bot 策略">
                      <option value="deprioritize">仅主任务 Bot</option>
                      <option value="ignore">忽略全部 Bot</option>
                      <option value="include">显示全部 Bot</option>
                    </select>
                  </label>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-dsh_hud_enabled" aria-label="DSH 会话监控" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>

              <div class="row sub-row has-switch" data-row="ai_hud_auto_show_trends">
                <div class="row-info">
                  <div class="row-title">任务结束自动显示趋势图</div>
                  <div class="row-desc">任务完成后先显示增长趋势图，再展示柱状复盘页；关闭则直接展示柱状图</div>
                  <div class="row-err" id="err-ai_hud_auto_trends_duration_sec"></div>
                </div>
                <div class="row-controls">
                  <label class="input-box" id="field-ai_hud_auto_trends_duration_sec">
                    <input type="number" id="opt-ai_hud_auto_trends_duration_sec" min="3" max="300" step="1" data-enable-by="ai_hud_auto_show_trends" aria-label="趋势图停留时长" />
                    <span class="input-unit">秒</span>
                  </label>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-ai_hud_auto_show_trends" aria-label="任务结束自动显示趋势图" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>
            </div>

            <div class="group">
              <h3 class="group-title">外设恢复</h3>
              <div class="row has-switch" data-row="stream_auto_wake">
                <div class="row-info">
                  <div class="row-title">Stream Deck 自动唤醒</div>
                  <div class="row-desc">Mac 唤醒后自动检测并恢复异常连接</div>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-stream_auto_wake" aria-label="Stream Deck 自动唤醒" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>
            </div>
          </section>

          <!-- 显示与通知 -->
          <section class="panel" id="panel-display" data-cat="display" hidden>
            <div class="panel-head">
              <h2 class="panel-title">显示与通知</h2>
              <p class="panel-desc">实体屏主题、亮度、通知停留与副屏入口设置（独立于本设置页配色）</p>
            </div>

            <div class="group">
              <div class="row" data-row="theme_mode">
                <div class="row-info">
                  <div class="row-title">实体屏主题</div>
                  <div class="row-desc">系统外观不可用时按下方时段切换。夜钟保持低亮。</div>
                </div>
                <div class="row-controls">
                  <label class="select-box wide" id="field-theme_mode">
                    <select id="opt-theme_mode" aria-label="实体屏主题">
                      <option value="classic">经典</option>
                      <option value="light">暖白</option>
                      <option value="dark">深色</option>
                      <option value="auto">自动定时</option>
                      <option value="system">跟随 macOS</option>
                    </select>
                  </label>
                </div>
              </div>

              <div class="row" data-row="light_hour">
                <div class="row-info">
                  <div class="row-title">暖白 / 深色开始时间</div>
                  <div class="row-desc">仅「自动定时」主题可编辑。本机整点 0 至 23 时，相同时使用 6 时和 19 时。</div>
                  <div class="row-err" id="err-light_hour"></div>
                  <div class="row-err" id="err-dark_hour"></div>
                </div>
                <div class="row-controls">
                  <label class="input-box" id="field-light_hour">
                    <span class="input-prefix">暖</span>
                    <input type="number" id="opt-light_hour" min="0" max="23" step="1" aria-label="暖白开始小时" />
                  </label>
                  <label class="input-box" id="field-dark_hour">
                    <span class="input-prefix">深</span>
                    <input type="number" id="opt-dark_hour" min="0" max="23" step="1" aria-label="深色开始小时" />
                  </label>
                </div>
              </div>

              <div class="row" data-row="brightness">
                <div class="row-info">
                  <div class="row-title">默认亮度</div>
                  <div class="row-desc">启动、唤醒及当前屏幕背光亮度</div>
                </div>
                <div class="row-controls">
                  <div class="range-wrap">
                    <input type="range" id="opt-brightness" min="0" max="100" step="1" aria-label="默认亮度" />
                    <span class="range-val" id="val-brightness">50%</span>
                  </div>
                </div>
              </div>

              <div class="row" data-row="notice_duration_sec">
                <div class="row-info">
                  <div class="row-title">系统通知默认时长</div>
                  <div class="row-desc">通知未指定时长时的默认停留秒数</div>
                  <div class="row-err" id="err-notice_duration_sec"></div>
                </div>
                <div class="row-controls">
                  <label class="input-box" id="field-notice_duration_sec">
                    <input type="number" id="opt-notice_duration_sec" min="1" max="300" step="1" aria-label="系统通知默认时长" />
                    <span class="input-unit">秒</span>
                  </label>
                </div>
              </div>

              <div class="row has-switch" data-row="to_black_patch">
                <div class="row-info">
                  <div class="row-title">息屏硬件快清</div>
                  <div class="row-desc">开启使用硬件快清 + 160×320 黑条；关闭改用保守整帧黑图</div>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-to_black_patch" aria-label="息屏硬件快清" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>

              <div class="row has-switch" data-row="ipad_enabled">
                <div class="row-info">
                  <div class="row-title">iPad 页面功能（/ipad）</div>
                  <div class="row-desc">开放 /ipad 全屏副屏（兼容 iPad 2 Safari）</div>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-ipad_enabled" aria-label="iPad 页面功能" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>
            </div>
          </section>

          <!-- HA 语音助手 -->
          <section class="panel" id="panel-voice" data-cat="voice" hidden>
            <div class="panel-head">
              <h2 class="panel-title">HA 语音助手</h2>
              <p class="panel-desc">主程序内置语音能力，复用 ha_api 连接 HA 原生 STT / Assist / 固定声线 TTS（Stream Deck：/api/sd/voice/toggle）</p>
            </div>

            <div class="group">
              <div class="row has-switch" data-row="ha_voice_enabled">
                <div class="row-info">
                  <div class="row-title">启用 HA 语音助手</div>
                  <div class="row-desc">关闭后立即取消进行中的语音会话并暂停小屏语音入口</div>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-ha_voice_enabled" aria-label="启用 HA 语音助手" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>

              <div class="row sub-row" data-row="ha_voice_output_mode">
                <div class="row-info">
                  <div class="row-title">语音播报出口</div>
                  <div class="row-desc">小屏 / Stream Deck 收到回复后的默认播报设备（小爱 Pro 跟随 HA 自定义声线开关）</div>
                </div>
                <div class="row-controls">
                  <label class="select-box wide" id="field-ha_voice_output_mode">
                    <select id="opt-ha_voice_output_mode" data-enable-by="ha_voice_enabled" aria-label="语音播报出口">
                      <option value="xiaoai">小爱音箱 Pro (HA)</option>
                      <option value="mac">Mac 音箱 (afplay)</option>
                      <option value="off">静音（仅小屏显示）</option>
                    </select>
                  </label>
                </div>
              </div>

              <div class="row sub-row has-switch" data-row="ha_voice_auto_overlay">
                <div class="row-info">
                  <div class="row-title">小屏语音反馈卡片</div>
                  <div class="row-desc">聆听中、思考中及 HA 回复自动弹出到小屏（静音模式仍可显示）</div>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-ha_voice_auto_overlay" data-enable-by="ha_voice_enabled" aria-label="小屏语音反馈卡片" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>

              <div class="row sub-row" data-row="ha_voice_reply_duration_sec">
                <div class="row-info">
                  <div class="row-title">回复卡片停留时长</div>
                  <div class="row-desc">HA 语音回复卡片在小屏上的显示秒数</div>
                  <div class="row-err" id="err-ha_voice_reply_duration_sec"></div>
                </div>
                <div class="row-controls">
                  <label class="input-box" id="field-ha_voice_reply_duration_sec">
                    <input type="number" id="opt-ha_voice_reply_duration_sec" min="3" max="120" step="1" data-enable-by="ha_voice_enabled" aria-label="回复卡片停留时长" />
                    <span class="input-unit">秒</span>
                  </label>
                </div>
              </div>

              <div class="row sub-row has-switch" data-row="ha_voice_allow_lan">
                <div class="row-info">
                  <div class="row-title">允许局域网语音访问</div>
                  <div class="row-desc">允许私有内网（10/172.16/192.168/100.64 段）设备触发语音与收听播报；若配置了 api_token 仍强制 Bearer 鉴权</div>
                </div>
                <div class="row-switch-slot">
                  <label class="switch">
                    <input type="checkbox" id="opt-ha_voice_allow_lan" data-enable-by="ha_voice_enabled" aria-label="允许局域网语音访问" />
                    <span class="track"><span class="thumb"></span></span>
                  </label>
                </div>
              </div>
            </div>
          </section>

          <!-- 扩展插件 -->
          <section class="panel" id="panel-plugins" data-cat="plugins" hidden>
            <div class="panel-head">
              <h2 class="panel-title">扩展插件</h2>
              <p class="panel-desc">由进程内插件管理器托管的可选扩展与外置项目桥接；增删插件自动在此列出</p>
            </div>
            <div class="plugin-list" id="plugin-list"></div>
          </section>
        </form>
      </main>
    </div>
  </div>

  <footer class="save-bar" role="region" aria-label="保存操作栏">
    <div class="save-bar-inner">
      <div class="bar-hint" id="bar-hint">
        <span class="bar-hint-full" id="bar-hint-full">写入 config.yaml 并实时生效</span>
        <span class="bar-hint-short" id="bar-hint-short">已同步</span>
      </div>
      <div class="bar-actions">
        <button type="button" class="btn" id="btn-reset" disabled>重置</button>
        <button type="button" class="btn primary" id="btn-save" disabled>保存设置</button>
      </div>
    </div>
  </footer>

  <div class="toast" id="toast" role="status" aria-live="polite"></div>

  <script>
    (function () {
      var INITIAL_SETTINGS = __INITIAL_SETTINGS__;
      var INITIAL_PLUGINS = __INITIAL_PLUGINS__;

      var CATEGORIES = [
        { id: 'automation', label: '自动联动' },
        { id: 'display', label: '显示与通知' },
        { id: 'voice', label: 'HA 语音助手' },
        { id: 'plugins', label: '扩展插件' }
      ];

      var CORE_FIELDS = [
        { key: 'media_auto_switch', cat: 'automation', type: 'bool' },
        { key: 'media_return_delay_sec', cat: 'automation', type: 'int', min: 0, max: 300, enableBy: 'media_auto_switch', label: '音乐停播返回延时' },
        { key: 'camera_auto_overlay', cat: 'automation', type: 'bool' },
        { key: 'camera_overlay_duration_sec', cat: 'automation', type: 'int', min: 3, max: 300, enableBy: 'camera_auto_overlay', label: '摄像头停留时长' },
        { key: 'ai_hud_auto_switch', cat: 'automation', type: 'bool' },
        { key: 'ai_hud_idle_return_sec', cat: 'automation', type: 'int', min: 0, max: 3600, enableBy: 'ai_hud_auto_switch', label: 'AI HUD 空闲返回时长' },
        { key: 'ai_hud_enabled', cat: 'automation', type: 'bool' },
        { key: 'codex_hud_enabled', cat: 'automation', type: 'bool' },
        { key: 'codex_hud_bot_mode', cat: 'automation', type: 'str', enableBy: 'codex_hud_enabled' },
        { key: 'dsh_hud_enabled', cat: 'automation', type: 'bool' },
        { key: 'dsh_hud_bot_mode', cat: 'automation', type: 'str', enableBy: 'dsh_hud_enabled' },
        { key: 'ai_hud_auto_show_trends', cat: 'automation', type: 'bool' },
        { key: 'ai_hud_auto_trends_duration_sec', cat: 'automation', type: 'int', min: 3, max: 300, enableBy: 'ai_hud_auto_show_trends', label: '趋势图停留时长' },
        { key: 'stream_auto_wake', cat: 'automation', type: 'bool' },
        { key: 'theme_mode', cat: 'display', type: 'str' },
        { key: 'light_hour', cat: 'display', type: 'int', min: 0, max: 23, label: '暖白开始小时' },
        { key: 'dark_hour', cat: 'display', type: 'int', min: 0, max: 23, label: '深色开始小时' },
        { key: 'brightness', cat: 'display', type: 'int', min: 0, max: 100, label: '默认亮度' },
        { key: 'notice_duration_sec', cat: 'display', type: 'int', min: 1, max: 300, label: '系统通知默认时长' },
        { key: 'to_black_patch', cat: 'display', type: 'bool' },
        { key: 'ipad_enabled', cat: 'display', type: 'bool' },
        { key: 'ha_voice_enabled', cat: 'voice', type: 'bool' },
        { key: 'ha_voice_output_mode', cat: 'voice', type: 'str', enableBy: 'ha_voice_enabled' },
        { key: 'ha_voice_auto_overlay', cat: 'voice', type: 'bool', enableBy: 'ha_voice_enabled' },
        { key: 'ha_voice_reply_duration_sec', cat: 'voice', type: 'int', min: 3, max: 120, enableBy: 'ha_voice_enabled', label: '回复卡片停留时长' },
        { key: 'ha_voice_allow_lan', cat: 'voice', type: 'bool', enableBy: 'ha_voice_enabled' }
      ];

      var sidebarEl = document.getElementById('sidebar-nav');
      var mobileSelectEl = document.getElementById('mobile-cat-select');
      var pluginListEl = document.getElementById('plugin-list');
      var pillEl = document.getElementById('status-pill');
      var barHintFullEl = document.getElementById('bar-hint-full');
      var barHintShortEl = document.getElementById('bar-hint-short');
      var ipadLinkEl = document.getElementById('ipad-link');
      var brValEl = document.getElementById('val-brightness');
      var resetBtn = document.getElementById('btn-reset');
      var saveBtn = document.getElementById('btn-save');
      var toastEl = document.getElementById('toast');

      var activeCat = 'automation';
      var expandedPluginId = INITIAL_PLUGINS.length > 0 ? INITIAL_PLUGINS[0].id : '';
      var pluginSnapshot = {};
      var pluginById = {};
      var saving = false;
      var toastTimer = null;
      var statusTimer = null;
      var lastErrors = {};

      function clone(obj) {
        return JSON.parse(JSON.stringify(obj));
      }

      function indexPlugins(list) {
        pluginById = {};
        pluginSnapshot = {};
        list.forEach(function (p) {
          pluginById[p.id] = p;
          pluginSnapshot[p.id] = clone(p.settings || {});
        });
      }

      indexPlugins(INITIAL_PLUGINS);

      function el(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
      }

      function showToast(text, isError) {
        toastEl.textContent = text;
        toastEl.className = 'toast show' + (isError ? ' error' : '');
        if (toastTimer) clearTimeout(toastTimer);
        toastTimer = setTimeout(function () {
          toastEl.classList.remove('show');
        }, isError ? 3400 : 2600);
      }

      function pluginInputId(pluginId, field) {
        if (field.legacy_setting_key) return 'opt-' + field.legacy_setting_key;
        return 'opt-' + pluginId + '-' + field.key;
      }

      function errDomId(pluginId, field) {
        return pluginInputId(pluginId, field).replace(/^opt-/, 'err-');
      }

      function formatTime(ts) {
        if (!ts) return '';
        try {
          var d = new Date(Number(ts) * 1000);
          var hh = String(d.getHours()).padStart(2, '0');
          var mm = String(d.getMinutes()).padStart(2, '0');
          var ss = String(d.getSeconds()).padStart(2, '0');
          return hh + ':' + mm + ':' + ss;
        } catch (e) {
          return '';
        }
      }

      function buildNav() {
        sidebarEl.innerHTML = '';
        mobileSelectEl.innerHTML = '';
        CATEGORIES.forEach(function (cat) {
          var btn = el('button', 'cat-btn');
          btn.type = 'button';
          btn.id = 'cat-btn-' + cat.id;
          btn.dataset.cat = cat.id;
          btn.appendChild(el('span', 'cat-label', cat.label));
          var meta = el('span', 'cat-meta');
          meta.appendChild(el('span', 'cat-dot'));
          var dirtyBadge = el('span', 'cat-badge', '0');
          dirtyBadge.id = 'cat-dirty-' + cat.id;
          var errBadge = el('span', 'cat-badge err', '!');
          errBadge.id = 'cat-err-' + cat.id;
          meta.appendChild(dirtyBadge);
          meta.appendChild(errBadge);
          btn.appendChild(meta);
          btn.addEventListener('click', function () {
            setRoute(cat.id, cat.id === 'plugins' ? expandedPluginId : '');
          });
          sidebarEl.appendChild(btn);

          var opt = el('option', '', cat.label);
          opt.value = cat.id;
          mobileSelectEl.appendChild(opt);
        });
        mobileSelectEl.addEventListener('change', function () {
          var nextCat = mobileSelectEl.value || 'automation';
          setRoute(nextCat, nextCat === 'plugins' ? expandedPluginId : '');
        });
      }

      function makeSwitch(id, checked, ariaLabel, onChange) {
        var lbl = el('label', 'switch');
        lbl.id = 'wrap-' + id;
        var inp = document.createElement('input');
        inp.type = 'checkbox';
        inp.id = id;
        inp.checked = Boolean(checked);
        if (ariaLabel) inp.setAttribute('aria-label', ariaLabel);
        var track = el('span', 'track');
        track.appendChild(el('span', 'thumb'));
        lbl.appendChild(inp);
        lbl.appendChild(track);
        inp.addEventListener('change', onChange);
        return lbl;
      }

      function buildNumericInput(id, field, val, onChange) {
        var box = el('label', 'input-box');
        box.id = id.replace(/^opt-/, 'field-');
        if (field.short_label) box.appendChild(el('span', 'input-prefix', field.short_label));
        var inp = document.createElement('input');
        inp.type = 'number';
        inp.id = id;
        inp.value = val !== undefined && val !== null ? String(val) : '';
        if (field.min !== null && field.min !== undefined) inp.min = String(field.min);
        if (field.max !== null && field.max !== undefined) inp.max = String(field.max);
        if (field.step !== null && field.step !== undefined) inp.step = String(field.step);
        inp.setAttribute('aria-label', field.label || field.key);
        inp.addEventListener('input', onChange);
        box.appendChild(inp);
        if (field.unit) box.appendChild(el('span', 'input-unit', field.unit));
        return box;
      }

      function buildPluginFieldControl(pluginId, field, value, onChange) {
        var id = pluginInputId(pluginId, field);
        if (field.type === 'str') {
          var tbox = el('label', 'text-box');
          tbox.id = id.replace(/^opt-/, 'field-');
          var tinp = document.createElement('input');
          tinp.type = 'text';
          tinp.id = id;
          tinp.value = value !== undefined && value !== null ? String(value) : '';
          if (field.placeholder) tinp.placeholder = field.placeholder;
          tinp.setAttribute('aria-label', field.label || field.key);
          tinp.addEventListener('input', onChange);
          tbox.appendChild(tinp);
          return tbox;
        }
        if (field.type === 'select') {
          var sbox = el('label', 'select-box wide');
          sbox.id = id.replace(/^opt-/, 'field-');
          var sel = document.createElement('select');
          sel.id = id;
          sel.setAttribute('aria-label', field.label || field.key);
          (field.options || []).forEach(function (o) {
            var opt = el('option', '', o.label);
            opt.value = o.value;
            sel.appendChild(opt);
          });
          sel.value = value !== undefined && value !== null ? String(value) : '';
          sel.addEventListener('change', onChange);
          sbox.appendChild(sel);
          return sbox;
        }
        if (field.type === 'int' || field.type === 'float') {
          return buildNumericInput(id, field, value, onChange);
        }
        return makeSwitch(id, value, field.label || field.key, onChange);
      }

      function renderPlugins() {
        pluginListEl.innerHTML = '';
        var single = INITIAL_PLUGINS.length === 1;
        INITIAL_PLUGINS.forEach(function (plugin) {
          var card = el('article', 'plugin-card');
          card.id = 'plugin-card-' + plugin.id;
          card.dataset.pluginId = plugin.id;
          var isExpanded = single || expandedPluginId === plugin.id;
          if (isExpanded) card.classList.add('expanded');

          var schema = plugin.schema || [];
          var settings = plugin.settings || {};
          var primaryField = null;
          var basicFields = [];
          var sourceFields = [];
          var advancedFields = [];
          schema.forEach(function (f) {
            if (f.group === 'primary') primaryField = f;
            else if (f.group === 'sources') sourceFields.push(f);
            else if (f.group === 'advanced') advancedFields.push(f);
            else basicFields.push(f);
          });

          var summary = el('div', 'plugin-summary');
          var toggleBtn = el('button', 'plugin-toggle-btn' + (single ? ' static' : ''));
          toggleBtn.type = 'button';
          toggleBtn.setAttribute('aria-expanded', isExpanded ? 'true' : 'false');
          toggleBtn.setAttribute('aria-controls', 'plugin-body-' + plugin.id);
          if (!single) {
            toggleBtn.appendChild(el('span', 'plugin-chevron', '▸'));
          }
          var headInfo = el('div', 'plugin-head-info');
          var titleLine = el('div', 'plugin-title-line');
          titleLine.appendChild(el('span', 'plugin-name', plugin.name));
          if (plugin.source_badge) {
            titleLine.appendChild(el('span', 'badge source', plugin.source_badge));
          }
          var sumStatus = el('span', 'badge neutral', '状态未知');
          sumStatus.id = 'plugin-sum-status-' + plugin.id;
          titleLine.appendChild(sumStatus);
          var sumDirty = el('span', 'badge warn', '');
          sumDirty.id = 'plugin-sum-dirty-' + plugin.id;
          sumDirty.hidden = true;
          titleLine.appendChild(sumDirty);
          var sumErr = el('span', 'badge error', '');
          sumErr.id = 'plugin-sum-err-' + plugin.id;
          sumErr.hidden = true;
          titleLine.appendChild(sumErr);
          headInfo.appendChild(titleLine);
          if (plugin.description) {
            headInfo.appendChild(el('div', 'plugin-desc', plugin.description));
          }
          toggleBtn.appendChild(headInfo);
          if (!single) {
            toggleBtn.addEventListener('click', function () {
              var next = expandedPluginId === plugin.id ? '' : plugin.id;
              expandedPluginId = next;
              syncPluginAccordion();
              if (next) {
                try { history.replaceState(null, '', '#plugins/' + next); } catch (e) {}
              } else {
                try { history.replaceState(null, '', '#plugins'); } catch (e) {}
              }
            });
          }
          summary.appendChild(toggleBtn);

          if (primaryField) {
            var actions = el('div', 'plugin-actions');
            var pid = pluginInputId(plugin.id, primaryField);
            actions.appendChild(makeSwitch(pid, settings[primaryField.key], primaryField.label, onDraftChanged));
            summary.appendChild(actions);
          }
          card.appendChild(summary);

          var body = el('div', 'plugin-body');
          body.id = 'plugin-body-' + plugin.id;
          body.hidden = !isExpanded;

          var strip = el('div', 'plugin-status-strip');
          var sleft = el('div', 'status-left');
          sleft.appendChild(el('span', '', '当前运行状态'));
          var bodyStatus = el('span', 'badge neutral', '状态未知');
          bodyStatus.id = 'plugin-status-' + plugin.id;
          sleft.appendChild(bodyStatus);
          var draftDelta = el('span', 'badge warn', '');
          draftDelta.id = 'plugin-delta-' + plugin.id;
          draftDelta.hidden = true;
          sleft.appendChild(draftDelta);
          strip.appendChild(sleft);
          var lastEl = el('span', 'status-last', '');
          lastEl.id = 'plugin-last-' + plugin.id;
          lastEl.hidden = true;
          strip.appendChild(lastEl);
          body.appendChild(strip);

          var noticeEl = el('div', 'plugin-notice warn', '');
          noticeEl.id = 'plugin-notice-' + plugin.id;
          noticeEl.hidden = true;
          body.appendChild(noticeEl);

          var warnEl = el('div', 'plugin-notice info', '');
          warnEl.id = 'plugin-warn-' + plugin.id;
          warnEl.hidden = true;
          body.appendChild(warnEl);

          basicFields.forEach(function (field) {
            var row = el('div', 'row' + (field.type === 'bool' ? ' has-switch' : ''));
            row.id = 'row-' + pluginInputId(plugin.id, field);
            var info = el('div', 'row-info');
            info.appendChild(el('div', 'row-title', field.label));
            if (field.description) info.appendChild(el('div', 'row-desc', field.description));
            var errDiv = el('div', 'row-err', '');
            errDiv.id = errDomId(plugin.id, field);
            info.appendChild(errDiv);
            row.appendChild(info);
            var ctrl = buildPluginFieldControl(plugin.id, field, settings[field.key], onDraftChanged);
            if (field.type === 'bool') {
              var slot = el('div', 'row-switch-slot');
              slot.appendChild(ctrl);
              row.appendChild(slot);
            } else {
              var ctrls = el('div', 'row-controls' + (field.type === 'str' ? ' grow' : ''));
              ctrls.appendChild(ctrl);
              row.appendChild(ctrls);
            }
            body.appendChild(row);
          });

          if (sourceFields.length > 0) {
            var sg = el('div', 'plugin-sources-group');
            var sh = el('div', 'plugin-subhead', sourceFields[0].group_label || '事件源');
            sg.appendChild(sh);
            sourceFields.forEach(function (field) {
              var row = el('div', 'row has-switch');
              row.id = 'row-' + pluginInputId(plugin.id, field);
              var info = el('div', 'row-info');
              info.appendChild(el('div', 'row-title', field.label));
              if (field.description) info.appendChild(el('div', 'row-desc', field.description));
              row.appendChild(info);
              var slot = el('div', 'row-switch-slot');
              slot.appendChild(buildPluginFieldControl(plugin.id, field, settings[field.key], onDraftChanged));
              row.appendChild(slot);
              sg.appendChild(row);
            });
            body.appendChild(sg);
          }

          if (advancedFields.length > 0) {
            var det = el('details', 'plugin-adv');
            det.id = 'plugin-adv-' + plugin.id;
            var sum = el('summary');
            sum.appendChild(el('span', 'adv-arrow', '▸'));
            sum.appendChild(el('span', '', plugin.advanced_title || '高级设置'));
            var advDirty = el('span', 'badge warn', '');
            advDirty.id = 'plugin-adv-dirty-' + plugin.id;
            advDirty.hidden = true;
            sum.appendChild(advDirty);
            var advErr = el('span', 'badge error', '');
            advErr.id = 'plugin-adv-err-' + plugin.id;
            advErr.hidden = true;
            sum.appendChild(advErr);
            det.appendChild(sum);

            var seenPairs = {};
            advancedFields.forEach(function (field) {
              if (field.pair_id) {
                if (seenPairs[field.pair_id]) return;
                seenPairs[field.pair_id] = true;
                var pair = advancedFields.filter(function (x) { return x.pair_id === field.pair_id; });
                var prow = el('div', 'row');
                var pinfo = el('div', 'row-info');
                pinfo.appendChild(el('div', 'row-title', field.pair_label || field.label));
                var descParts = pair.map(function (x) {
                  return (x.short_label || x.label) + ' ' + x.min + '–' + x.max + (x.unit || '');
                });
                pinfo.appendChild(el('div', 'row-desc', descParts.join(' · ')));
                pair.forEach(function (x) {
                  var ed = el('div', 'row-err', '');
                  ed.id = errDomId(plugin.id, x);
                  pinfo.appendChild(ed);
                });
                prow.appendChild(pinfo);
                var pctrls = el('div', 'row-controls grow');
                var grid = el('div', 'pair-grid');
                pair.forEach(function (x) {
                  grid.appendChild(buildPluginFieldControl(plugin.id, x, settings[x.key], onDraftChanged));
                });
                pctrls.appendChild(grid);
                prow.appendChild(pctrls);
                det.appendChild(prow);
              } else {
                var arow = el('div', 'row');
                arow.id = 'row-' + pluginInputId(plugin.id, field);
                var ainfo = el('div', 'row-info');
                ainfo.appendChild(el('div', 'row-title', field.label));
                var rangeTxt = (field.min !== null && field.max !== null) ? ('范围 ' + field.min + '–' + field.max + (field.unit || '')) : '';
                var dtxt = field.description ? (rangeTxt ? field.description + '（' + rangeTxt + '）' : field.description) : rangeTxt;
                if (dtxt) ainfo.appendChild(el('div', 'row-desc', dtxt));
                var aerr = el('div', 'row-err', '');
                aerr.id = errDomId(plugin.id, field);
                ainfo.appendChild(aerr);
                arow.appendChild(ainfo);
                var actrls = el('div', 'row-controls');
                actrls.appendChild(buildPluginFieldControl(plugin.id, field, settings[field.key], onDraftChanged));
                arow.appendChild(actrls);
                det.appendChild(arow);
              }
            });
            body.appendChild(det);
          }

          card.appendChild(body);
          pluginListEl.appendChild(card);
        });
        updatePluginStatusViews();
      }

      function syncPluginAccordion() {
        var single = INITIAL_PLUGINS.length === 1;
        INITIAL_PLUGINS.forEach(function (plugin) {
          var card = document.getElementById('plugin-card-' + plugin.id);
          var body = document.getElementById('plugin-body-' + plugin.id);
          if (!card || !body) return;
          var btn = card.querySelector('.plugin-toggle-btn');
          var open = single || expandedPluginId === plugin.id;
          card.classList.toggle('expanded', open);
          body.hidden = !open;
          if (btn) btn.setAttribute('aria-expanded', open ? 'true' : 'false');
        });
      }

      function updatePluginStatusViews() {
        INITIAL_PLUGINS.forEach(function (plugin) {
          var st = plugin.status || { state: 'unknown', label: '状态未知', tone: 'neutral', detail: '' };
          var tone = st.tone || 'neutral';
          var label = st.label || '状态未知';
          ['plugin-sum-status-', 'plugin-status-'].forEach(function (prefix) {
            var node = document.getElementById(prefix + plugin.id);
            if (!node) return;
            node.className = 'badge ' + tone;
            node.textContent = label;
          });
          var lastEl = document.getElementById('plugin-last-' + plugin.id);
          if (lastEl) {
            if (st.last_activity) {
              var t = formatTime(st.last_activity_at);
              lastEl.textContent = '最近推送：' + st.last_activity + (t ? '（' + t + '）' : '');
              lastEl.hidden = false;
            } else {
              lastEl.hidden = true;
            }
          }
          var noticeEl = document.getElementById('plugin-notice-' + plugin.id);
          if (noticeEl) {
            if (st.detail) {
              noticeEl.textContent = st.detail;
              noticeEl.className = 'plugin-notice ' + (tone === 'error' ? 'error' : (tone === 'warn' ? 'warn' : 'info'));
              noticeEl.hidden = false;
            } else {
              noticeEl.hidden = true;
            }
          }
          var deltaEl = document.getElementById('plugin-delta-' + plugin.id);
          if (deltaEl) {
            var enField = (plugin.schema || []).filter(function (f) { return f.key === 'enabled'; })[0];
            if (enField) {
              var inp = document.getElementById(pluginInputId(plugin.id, enField));
              var origEn = Boolean((pluginSnapshot[plugin.id] || {}).enabled);
              if (inp && inp.checked !== origEn) {
                deltaEl.textContent = inp.checked ? '保存后启用' : '保存后停用';
                deltaEl.hidden = false;
              } else {
                deltaEl.hidden = true;
              }
            }
          }
          var warnEl = document.getElementById('plugin-warn-' + plugin.id);
          if (warnEl) {
            var warns = [];
            if (plugin.id === 'pixel_cat') {
              var en = document.getElementById('opt-pixel_cat-enabled');
              var s1 = document.getElementById('opt-pixel_cat-ai_enabled');
              var s2 = document.getElementById('opt-pixel_cat-system_enabled');
              var s3 = document.getElementById('opt-pixel_cat-media_enabled');
              if (en && en.checked && s1 && s2 && s3 && !s1.checked && !s2.checked && !s3.checked) {
                warns.push('未选择事件源（可先保存，开启任一源后才会向像素猫推送）');
              }
            } else if (plugin.warnings && plugin.warnings.length) {
              warns = plugin.warnings;
            }
            if (warns.length) {
              warnEl.textContent = warns.join('；');
              warnEl.hidden = false;
            } else {
              warnEl.hidden = true;
            }
          }
        });
      }

      function applyCoreValues() {
        CORE_FIELDS.forEach(function (f) {
          var input = document.getElementById('opt-' + f.key);
          if (!input) return;
          if (f.type === 'bool') input.checked = Boolean(INITIAL_SETTINGS[f.key]);
          else input.value = INITIAL_SETTINGS[f.key] !== undefined ? String(INITIAL_SETTINGS[f.key]) : '';
        });
      }

      function applyPluginValues() {
        INITIAL_PLUGINS.forEach(function (plugin) {
          var snap = pluginSnapshot[plugin.id] || {};
          (plugin.schema || []).forEach(function (field) {
            var inp = document.getElementById(pluginInputId(plugin.id, field));
            if (!inp) return;
            if (field.type === 'bool') inp.checked = Boolean(snap[field.key]);
            else inp.value = snap[field.key] !== undefined && snap[field.key] !== null ? String(snap[field.key]) : '';
          });
        });
      }

      function setControlDisabled(id, disabled) {
        var inp = document.getElementById(id);
        if (inp) inp.disabled = disabled;
        var sw = inp ? inp.closest('.switch') : null;
        if (sw) sw.classList.toggle('disabled', disabled);
        var field = document.getElementById(id.replace(/^opt-/, 'field-'));
        if (field) field.classList.toggle('disabled', disabled);
      }

      function refreshDisabledStates() {
        var themeSel = document.getElementById('opt-theme_mode');
        var isAutoTheme = Boolean(themeSel && themeSel.value === 'auto');
        setControlDisabled('opt-light_hour', !isAutoTheme);
        setControlDisabled('opt-dark_hour', !isAutoTheme);

        CORE_FIELDS.forEach(function (f) {
          if (f.key === 'brightness' && brValEl) {
            var br = document.getElementById('opt-brightness');
            if (br) brValEl.textContent = br.value + '%';
          }
          if (f.key === 'ipad_enabled' && ipadLinkEl) {
            var ip = document.getElementById('opt-ipad_enabled');
            if (ip) ipadLinkEl.classList.toggle('dimmed', !ip.checked);
          }
          if (f.enableBy) {
            var master = document.getElementById('opt-' + f.enableBy);
            setControlDisabled('opt-' + f.key, Boolean(master && !master.checked));
          }
        });

        INITIAL_PLUGINS.forEach(function (plugin) {
          var schema = plugin.schema || [];
          var byKey = {};
          schema.forEach(function (f) { byKey[f.key] = f; });
          var enField = byKey.enabled;
          var enInp = enField ? document.getElementById(pluginInputId(plugin.id, enField)) : null;
          var pluginOn = enInp ? Boolean(enInp.checked) : true;
          schema.forEach(function (f) {
            if (f.key === 'enabled') return;
            var disabled = !pluginOn;
            if (!disabled && f.enable_by && f.enable_by !== 'enabled' && byKey[f.enable_by]) {
              var parentInp = document.getElementById(pluginInputId(plugin.id, byKey[f.enable_by]));
              if (parentInp && !parentInp.checked) disabled = true;
            }
            setControlDisabled(pluginInputId(plugin.id, f), disabled);
          });
          if (plugin.id === 'desk_console') {
            var deskNav = document.getElementById('desk-link');
            if (deskNav) deskNav.classList.toggle('dimmed', !pluginOn);
          }
        });
      }

      function computeDiff() {
        var dirtyByCat = { automation: 0, display: 0, voice: 0, plugins: 0 };
        var dirtyByPlugin = {};
        var dirtyAdvByPlugin = {};
        var total = 0;

        CORE_FIELDS.forEach(function (f) {
          var inp = document.getElementById('opt-' + f.key);
          if (!inp) return;
          var orig = INITIAL_SETTINGS[f.key];
          var changed = false;
          if (f.type === 'bool') {
            changed = inp.checked !== Boolean(orig);
          } else if (f.type === 'str') {
            changed = String(inp.value || '') !== String(orig || '');
          } else {
            var raw = String(inp.value || '').trim();
            changed = raw === '' || isNaN(Number(raw)) || Math.round(Number(raw)) !== Number(orig);
          }
          if (changed) {
            dirtyByCat[f.cat] = (dirtyByCat[f.cat] || 0) + 1;
            total += 1;
          }
        });

        INITIAL_PLUGINS.forEach(function (plugin) {
          var snap = pluginSnapshot[plugin.id] || {};
          var pCount = 0;
          var advCount = 0;
          (plugin.schema || []).forEach(function (f) {
            var inp = document.getElementById(pluginInputId(plugin.id, f));
            if (!inp) return;
            var orig = snap[f.key];
            var changed = false;
            if (f.type === 'bool') {
              changed = inp.checked !== Boolean(orig);
            } else if (f.type === 'str' || f.type === 'select') {
              var sv = f.type === 'str' ? String(inp.value || '').trim() : String(inp.value || '');
              var ov = f.type === 'str' ? String(orig || '').trim() : String(orig || '');
              changed = sv !== ov;
            } else if (f.type === 'float') {
              var rf = String(inp.value || '').trim();
              changed = rf === '' || isNaN(Number(rf)) || Math.abs(Number(rf) - Number(orig)) > 1e-6;
            } else {
              var ri = String(inp.value || '').trim();
              changed = ri === '' || isNaN(Number(ri)) || Math.round(Number(ri)) !== Number(orig);
            }
            if (changed) {
              pCount += 1;
              if (f.group === 'advanced') advCount += 1;
            }
          });
          if (pCount > 0) {
            dirtyByPlugin[plugin.id] = pCount;
            dirtyAdvByPlugin[plugin.id] = advCount;
            dirtyByCat.plugins += pCount;
            total += pCount;
          }
        });

        var catsTouched = 0;
        CATEGORIES.forEach(function (c) {
          if (dirtyByCat[c.id] > 0) catsTouched += 1;
        });

        return {
          dirtyByCat: dirtyByCat,
          dirtyByPlugin: dirtyByPlugin,
          dirtyAdvByPlugin: dirtyAdvByPlugin,
          total: total,
          catsTouched: catsTouched
        };
      }

      function clearErrors() {
        lastErrors = {};
        document.querySelectorAll('.invalid').forEach(function (n) { n.classList.remove('invalid'); });
        document.querySelectorAll('.has-error').forEach(function (n) { n.classList.remove('has-error'); });
        document.querySelectorAll('.row-err').forEach(function (n) { n.textContent = ''; });
      }

      function renderIndicators(diff) {
        var errByCat = { automation: 0, display: 0, voice: 0, plugins: 0 };
        var errByPlugin = {};
        var errAdvByPlugin = {};
        Object.keys(lastErrors).forEach(function (id) {
          var meta = lastErrors[id];
          errByCat[meta.cat] = (errByCat[meta.cat] || 0) + 1;
          if (meta.pluginId) {
            errByPlugin[meta.pluginId] = (errByPlugin[meta.pluginId] || 0) + 1;
            if (meta.isAdv) errAdvByPlugin[meta.pluginId] = (errAdvByPlugin[meta.pluginId] || 0) + 1;
          }
        });
        var totalErr = Object.keys(lastErrors).length;

        CATEGORIES.forEach(function (c) {
          var btn = document.getElementById('cat-btn-' + c.id);
          var dBadge = document.getElementById('cat-dirty-' + c.id);
          var eBadge = document.getElementById('cat-err-' + c.id);
          var dCnt = diff.dirtyByCat[c.id] || 0;
          var eCnt = errByCat[c.id] || 0;
          if (btn) {
            btn.classList.toggle('has-dirty', dCnt > 0);
            btn.classList.toggle('has-error', eCnt > 0);
            btn.setAttribute('aria-label', c.label + (eCnt ? '（' + eCnt + ' 项错误）' : (dCnt ? '（' + dCnt + ' 项未保存）' : '')));
          }
          if (dBadge) dBadge.textContent = String(dCnt);
          if (eBadge) eBadge.textContent = '!';
        });

        Array.prototype.forEach.call(mobileSelectEl.options, function (opt) {
          var cat = CATEGORIES.filter(function (c) { return c.id === opt.value; })[0];
          if (!cat) return;
          var dCnt = diff.dirtyByCat[cat.id] || 0;
          var eCnt = errByCat[cat.id] || 0;
          opt.textContent = cat.label + (eCnt ? '（' + eCnt + ' 项错误）' : (dCnt ? '（' + dCnt + ' 项未保存）' : ''));
        });

        INITIAL_PLUGINS.forEach(function (plugin) {
          var dCnt = diff.dirtyByPlugin[plugin.id] || 0;
          var adCnt = diff.dirtyAdvByPlugin[plugin.id] || 0;
          var eCnt = errByPlugin[plugin.id] || 0;
          var aeCnt = errAdvByPlugin[plugin.id] || 0;
          var sd = document.getElementById('plugin-sum-dirty-' + plugin.id);
          var se = document.getElementById('plugin-sum-err-' + plugin.id);
          var ad = document.getElementById('plugin-adv-dirty-' + plugin.id);
          var ae = document.getElementById('plugin-adv-err-' + plugin.id);
          var card = document.getElementById('plugin-card-' + plugin.id);
          if (sd) { sd.textContent = dCnt + ' 项未保存'; sd.hidden = dCnt === 0 || eCnt > 0; }
          if (se) { se.textContent = eCnt + ' 项错误'; se.hidden = eCnt === 0; }
          if (ad) { ad.textContent = adCnt + ' 项修改'; ad.hidden = adCnt === 0 || aeCnt > 0; }
          if (ae) { ae.textContent = aeCnt + ' 项错误'; ae.hidden = aeCnt === 0; }
          if (card) card.classList.toggle('has-error', eCnt > 0);
        });

        if (!saving) {
          resetBtn.disabled = diff.total === 0;
          saveBtn.disabled = diff.total === 0;
          if (totalErr > 0) {
            pillEl.className = 'status-pill error';
            pillEl.textContent = '校验未通过 · ' + totalErr + ' 项';
          } else if (diff.total > 0) {
            pillEl.className = 'status-pill dirty';
            pillEl.textContent = '未保存 · ' + diff.total + ' 项';
          } else {
            pillEl.className = 'status-pill';
            pillEl.textContent = '已同步';
          }
          if (diff.total > 0) {
            barHintFullEl.textContent = '已修改 ' + diff.total + ' 项，涉及 ' + diff.catsTouched + ' 个分类 · ⌘/Ctrl+S';
            barHintShortEl.textContent = diff.total + ' 项未保存';
            document.getElementById('bar-hint').classList.add('dirty');
          } else {
            barHintFullEl.textContent = '写入 config.yaml 并实时生效';
            barHintShortEl.textContent = '已同步';
            document.getElementById('bar-hint').classList.remove('dirty');
          }
        }
      }

      function onDraftChanged() {
        refreshDisabledStates();
        updatePluginStatusViews();
        renderIndicators(computeDiff());
      }

      function parseHash() {
        var raw = (window.location.hash || '').replace(/^#/, '');
        if (!raw) return { cat: 'automation', pluginId: '' };
        var parts = raw.split('/');
        var cat = parts[0];
        var known = CATEGORIES.some(function (c) { return c.id === cat; });
        if (!known) return { cat: 'automation', pluginId: '' };
        return { cat: cat, pluginId: parts[1] || '' };
      }

      function setRoute(cat, pluginId, skipHash) {
        activeCat = CATEGORIES.some(function (c) { return c.id === cat; }) ? cat : 'automation';
        if (activeCat === 'plugins' && pluginId && pluginById[pluginId]) {
          expandedPluginId = pluginId;
        }
        CATEGORIES.forEach(function (c) {
          var panel = document.getElementById('panel-' + c.id);
          if (panel) panel.hidden = c.id !== activeCat;
          var btn = document.getElementById('cat-btn-' + c.id);
          if (btn) {
            if (c.id === activeCat) btn.setAttribute('aria-current', 'page');
            else btn.removeAttribute('aria-current');
          }
        });
        mobileSelectEl.value = activeCat;
        if (activeCat === 'plugins') syncPluginAccordion();
        if (!skipHash) {
          var h = '#' + activeCat + (activeCat === 'plugins' && expandedPluginId ? '/' + expandedPluginId : '');
          if (window.location.hash !== h) {
            window.location.hash = h;
          }
        }
      }

      function markError(inputId, cat, message, pluginId, isAdv) {
        lastErrors[inputId] = { cat: cat, message: message, pluginId: pluginId || '', isAdv: Boolean(isAdv) };
        var fieldBox = document.getElementById(inputId.replace(/^opt-/, 'field-'));
        if (fieldBox) fieldBox.classList.add('invalid');
        var errEl = document.getElementById(inputId.replace(/^opt-/, 'err-'));
        if (errEl) {
          errEl.textContent = message;
          var row = errEl.closest('.row');
          if (row) row.classList.add('has-error');
        }
      }

      function revealAndFocusError(first) {
        setRoute(first.cat, first.pluginId);
        if (first.pluginId && first.isAdv) {
          var det = document.getElementById('plugin-adv-' + first.pluginId);
          if (det) det.open = true;
        }
        var inp = document.getElementById(first.inputId);
        if (inp) {
          setTimeout(function () {
            try { inp.scrollIntoView({ behavior: 'smooth', block: 'center' }); } catch (e) {}
            if (!inp.disabled) {
              try { inp.focus(); } catch (e) {}
            }
          }, 20);
        }
      }

      function validateAll() {
        clearErrors();
        var coreOut = {};
        var pluginsOut = {};
        var firstErr = null;

        function record(inputId, cat, msg, pluginId, isAdv) {
          markError(inputId, cat, msg, pluginId, isAdv);
          if (!firstErr) firstErr = { inputId: inputId, cat: cat, message: msg, pluginId: pluginId || '', isAdv: Boolean(isAdv) };
        }

        CORE_FIELDS.forEach(function (f) {
          var inp = document.getElementById('opt-' + f.key);
          if (!inp) return;
          var orig = INITIAL_SETTINGS[f.key];
          if (f.type === 'bool') {
            if (inp.checked !== Boolean(orig)) coreOut[f.key] = inp.checked;
            return;
          }
          if (f.type === 'str') {
            if (String(inp.value || '') !== String(orig || '')) coreOut[f.key] = String(inp.value || '');
            return;
          }
          var raw = String(inp.value || '').trim();
          var num = Number(raw);
          if (raw === '' || isNaN(num) || num < f.min || num > f.max) {
            record('opt-' + f.key, f.cat, (f.label || f.key) + '需在 ' + f.min + '–' + f.max + ' 之间', '', false);
            return;
          }
          var iv = Math.round(num);
          if (iv !== Number(orig)) coreOut[f.key] = iv;
        });

        INITIAL_PLUGINS.forEach(function (plugin) {
          var snap = pluginSnapshot[plugin.id] || {};
          var pDiff = {};
          (plugin.schema || []).forEach(function (f) {
            var id = pluginInputId(plugin.id, f);
            var inp = document.getElementById(id);
            if (!inp) return;
            var orig = snap[f.key];
            if (f.type === 'bool') {
              if (inp.checked !== Boolean(orig)) pDiff[f.key] = inp.checked;
              return;
            }
            if (f.type === 'str') {
              var s = String(inp.value || '').trim();
              if (!s) {
                record(id, 'plugins', (f.label || f.key) + '不能为空', plugin.id, f.group === 'advanced');
                return;
              }
              if (s.indexOf(' ') >= 0) {
                record(id, 'plugins', (f.label || f.key) + '不能包含空格', plugin.id, f.group === 'advanced');
                return;
              }
              if (s !== String(orig || '').trim()) pDiff[f.key] = s;
              return;
            }
            if (f.type === 'select') {
              if (String(inp.value || '') !== String(orig || '')) pDiff[f.key] = String(inp.value || '');
              return;
            }
            var raw = String(inp.value || '').trim();
            var num = Number(raw);
            if (raw === '' || isNaN(num) || num < f.min || num > f.max) {
              record(id, 'plugins', (f.label || f.key) + '需在 ' + f.min + '–' + f.max + (f.unit || '') + ' 之间', plugin.id, f.group === 'advanced');
              return;
            }
            if (f.type === 'float') {
              var fv = Math.round(num * 100) / 100;
              if (Math.abs(fv - Number(orig)) > 1e-6) pDiff[f.key] = fv;
            } else {
              var iv = Math.round(num);
              if (iv !== Number(orig)) pDiff[f.key] = iv;
            }
          });
          if (Object.keys(pDiff).length > 0) pluginsOut[plugin.id] = pDiff;
        });

        return { coreOut: coreOut, pluginsOut: pluginsOut, firstErr: firstErr };
      }

      function saveSettings() {
        var diff = computeDiff();
        if (saving || diff.total === 0) return;
        var v = validateAll();
        if (v.firstErr) {
          renderIndicators(diff);
          revealAndFocusError(v.firstErr);
          showToast(v.firstErr.message, true);
          return;
        }
        var payload = v.coreOut;
        if (Object.keys(v.pluginsOut).length > 0) {
          payload.plugins = v.pluginsOut;
        }

        saving = true;
        saveBtn.disabled = true;
        resetBtn.disabled = true;
        barHintFullEl.textContent = '保存中...';
        barHintShortEl.textContent = '保存中...';

        fetch('/api/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        }).then(function (resp) {
          return resp.json().catch(function () { return {}; }).then(function (data) {
            if (!resp.ok) {
              var detail = data && data.detail;
              var err = new Error(typeof detail === 'string' ? detail : ((detail && detail.message) || ('HTTP ' + resp.status)));
              err.detail = detail;
              throw err;
            }
            return data;
          });
        }).then(function (data) {
          if (data.settings) INITIAL_SETTINGS = data.settings;
          if (data.plugins) {
            INITIAL_PLUGINS = data.plugins;
            indexPlugins(INITIAL_PLUGINS);
          }
          saving = false;
          clearErrors();
          applyCoreValues();
          applyPluginValues();
          onDraftChanged();

          var warnNotes = [];
          INITIAL_PLUGINS.forEach(function (p) {
            var st = p.status || {};
            if (p.settings && p.settings.enabled && (st.tone === 'warn' || st.tone === 'error')) {
              warnNotes.push(p.name + '：' + st.label);
            }
          });
          showToast(warnNotes.length ? ('设置已保存（' + warnNotes.join('；') + '）') : '设置已保存并生效', false);
        }).catch(function (err) {
          saving = false;
          var d = err && err.detail;
          if (d && typeof d === 'object' && d.plugin_id && d.field && pluginById[d.plugin_id]) {
            var fld = (pluginById[d.plugin_id].schema || []).filter(function (x) { return x.key === d.field; })[0];
            if (fld) {
              var eid = pluginInputId(d.plugin_id, fld);
              markError(eid, 'plugins', d.message || err.message, d.plugin_id, fld.group === 'advanced');
              revealAndFocusError({ inputId: eid, cat: 'plugins', pluginId: d.plugin_id, isAdv: fld.group === 'advanced' });
            }
          }
          renderIndicators(computeDiff());
          showToast('保存失败：' + err.message, true);
        });
      }

      function refreshLiveStatuses() {
        if (document.hidden || activeCat !== 'plugins') return;
        fetch('/api/plugins/status', { cache: 'no-store' })
          .then(function (r) { return r.ok ? r.json() : null; })
          .then(function (data) {
            if (!data || !data.plugins) return;
            INITIAL_PLUGINS.forEach(function (p) {
              var entry = data.plugins[p.id];
              if (!entry) return;
              if (entry.status) p.status = entry.status;
              if (entry.warnings) p.warnings = entry.warnings;
            });
            updatePluginStatusViews();
          }).catch(function () {});
      }

      buildNav();
      renderPlugins();
      applyCoreValues();
      applyPluginValues();

      CORE_FIELDS.forEach(function (f) {
        var inp = document.getElementById('opt-' + f.key);
        if (!inp) return;
        var evt = (f.type === 'bool' || f.type === 'str') ? 'change' : 'input';
        inp.addEventListener(evt, onDraftChanged);
      });

      resetBtn.addEventListener('click', function () {
        var diff = computeDiff();
        if (diff.total === 0) return;
        if (diff.catsTouched > 1 && !window.confirm('放弃 ' + diff.catsTouched + ' 个分类的 ' + diff.total + ' 项修改？')) {
          return;
        }
        clearErrors();
        applyCoreValues();
        applyPluginValues();
        onDraftChanged();
        showToast('已恢复最近保存状态', false);
      });

      saveBtn.addEventListener('click', saveSettings);
      document.getElementById('settings-form').addEventListener('submit', function (e) {
        e.preventDefault();
        saveSettings();
      });

      document.addEventListener('keydown', function (e) {
        if ((e.metaKey || e.ctrlKey) && (e.key === 's' || e.key === 'S')) {
          e.preventDefault();
          saveSettings();
        }
      });

      window.addEventListener('hashchange', function () {
        var r = parseHash();
        setRoute(r.cat, r.pluginId, true);
      });

      window.addEventListener('beforeunload', function (e) {
        if (computeDiff().total > 0) {
          e.preventDefault();
          e.returnValue = '';
        }
      });

      var initRoute = parseHash();
      setRoute(initRoute.cat, initRoute.pluginId, true);
      onDraftChanged();
      statusTimer = setInterval(refreshLiveStatuses, 15000);
      window.addEventListener('unload', function () { if (statusTimer) clearInterval(statusTimer); });
    })();
  </script>
</body>
</html>
"""


def _escape_attr(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def render_plugin_nav_html(nav_links: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for link in nav_links:
        label = _escape_attr(link.get("label") or "")
        href = _escape_attr(link.get("href") or "/")
        link_id = _escape_attr(link.get("id") or "")
        dimmed = bool(link.get("active_when_enabled", True) and not link.get("enabled", True))
        cls = "nav-pill dimmed" if dimmed else "nav-pill"
        id_attr = f' id="{link_id}"' if link_id else ""
        parts.append(f'<a class="{cls}"{id_attr} href="{href}">{label}</a>')
    return "\n        ".join(parts)


def render_settings_html(
    initial_settings: dict[str, Any],
    initial_plugins: list[dict[str, Any]],
    nav_links: list[dict[str, Any]],
) -> str:
    """Render the categorized /settings page with metadata-driven plugin panels."""
    return (
        _SETTINGS_TEMPLATE.replace("__PLUGIN_NAV_HTML__", render_plugin_nav_html(nav_links))
        .replace("__INITIAL_SETTINGS__", _safe_json_for_script(initial_settings))
        .replace("__INITIAL_PLUGINS__", _safe_json_for_script(initial_plugins))
    )
