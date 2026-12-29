"""Xiaomi 5 / MIUI 10 compatible Terracotta split-screen desk console HTML (/desk)."""

from __future__ import annotations

import json
from typing import Any

from .monitor import DEFAULT_QUICK_QUERIES

_THEME_HEAD = """
<meta name="theme-color" content="#faf9f5">
<script>
(function () {
  var key = "desk-console-theme";
  var root = document.documentElement;
  var meta = document.querySelector('meta[name="theme-color"]');
  var dark = false;
  try { dark = window.localStorage.getItem(key) === "dark"; } catch (e) {}

  function applyTheme() {
    root.setAttribute("data-theme", dark ? "dark" : "light");
    if (meta) meta.content = dark ? "#211f1d" : "#faf9f5";
  }
  applyTheme();

  document.addEventListener("DOMContentLoaded", function () {
    var button = document.getElementById("themeBtn");
    if (!button) return;
    function updateLabel() {
      button.title = dark ? "切换到浅色" : "切换到暗色";
      button.setAttribute("aria-label", button.title);
    }
    updateLabel();
    button.onclick = function () {
      dark = !dark;
      applyTheme();
      updateLabel();
      try { window.localStorage.setItem(key, dark ? "dark" : "light"); } catch (e) {}
    };
  });
})();
</script>
<style>
  :root {
    --canvas: #f1efe8;
    --paper: #fffefa;
    --ink: #302c27;
    --muted: #71695f;
    --placeholder: #786f65;
    --accent-text: #9f482b;
    --tint: #f9e7dc;
    --soft: #f5f3ed;
    --line: #e9e4db;
    --accent: #bd5735;
    --on-accent: white;
    --red: #b6373d;
    --tile: #f8f6f0;
    --assist: #fbefe5;
    --field: #fbfaf6;
    --target: #fbf1e9;
    --accent-line: #e7ccba;
    --online: #64845b;
    --ok: #526842;
    --ok-bg: #eef1e5;
    --warn: #915100;
    --warn-bg: #fff2d9;
    --alert-bg: #fff0f0;
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --canvas: #191816;
    --paper: #242220;
    --ink: #f5efe7;
    --muted: #c0b6ab;
    --placeholder: #b2a79d;
    --accent-text: #ffad88;
    --tint: #503429;
    --soft: #35312e;
    --line: #49433e;
    --accent: #ed926a;
    --on-accent: #301a10;
    --red: #ff9390;
    --tile: #312e2a;
    --assist: #3d2d26;
    --field: #2b2825;
    --target: #392c25;
    --accent-line: #75503e;
    --online: #a3c48e;
    --ok: #bedba6;
    --ok-bg: #303d2b;
    --warn: #ffd391;
    --warn-bg: #483621;
    --alert-bg: #4d2929;
  }
  #themeBtn {
    display: inline-flex; align-items: center; justify-content: center;
    padding: 0; width: 34px; height: 34px; border-radius: 10px;
    background: var(--tint); color: var(--accent-text);
  }
  #themeBtn svg { width: 19px; height: 19px; }
  #themeBtn .sun, [data-theme="dark"] #themeBtn .contrast { display: none; }
  [data-theme="dark"] #themeBtn .sun { display: block; }
"""

_THEME_BUTTON = """
<button type="button" id="themeBtn" class="tbtn" aria-label="切换到暗色" title="切换到暗色">
  <svg class="contrast" viewBox="0 0 24 24" fill="none" aria-hidden="true">
    <circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="1.8"/>
    <path d="M12 3a9 9 0 0 0 0 18Z" fill="currentColor"/>
  </svg>
  <svg class="sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
    <circle cx="12" cy="12" r="4"/>
    <path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>
  </svg>
</button>
"""

_CONSOLE_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<meta name="mobile-web-app-capable" content="yes">
<title>__PAGE_TITLE__</title>
""" + _THEME_HEAD + r"""
  :root {
    --bar: 48px;
    --pad: 10px;
    --space: 8px;
    --control: 40px;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; height: 100%; }
  body {
    color: var(--ink);
    background: var(--canvas);
    font: 13px/1.4 -apple-system, "PingFang SC", "MiSans", "Noto Sans CJK SC", sans-serif;
    font-variant-numeric: tabular-nums;
    -webkit-text-size-adjust: 100%;
  }
  button, input, textarea {
    color: inherit;
    font: inherit;
    border: 0;
    border-radius: 10px;
    background: var(--soft);
    outline-offset: -2px;
    outline-color: var(--accent-text);
    min-width: 0;
  }
  button {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0 9px;
    white-space: nowrap;
    cursor: pointer;
    font-weight: 500;
    flex-shrink: 0;
    touch-action: manipulation;
  }
  button:disabled { opacity: .52; cursor: default; }
  button:active:not(:disabled), .suggest-body:active, .target-main:active { filter: brightness(.91); }
  input, textarea { border: 1px solid var(--line); padding: 0 10px; font-size: 14px; }
  input:focus, textarea:focus { background: var(--paper); outline: none; border-color: var(--accent); }
  ::placeholder { color: var(--placeholder); opacity: 1; }
  .icon {
    display: inline-block;
    width: 17px;
    height: 17px;
    fill: none;
    stroke: currentColor;
    stroke-width: 1.85;
    stroke-linecap: round;
    stroke-linejoin: round;
    flex: none;
    vertical-align: middle;
  }
  .topbar, .tabs, .top-right, .pane-hdr, .pane-title, .assist-meta, .ctrl-row,
  .orca-meta, .target-top, .target-card, .target-actions, .suggest-card, .r-top, .chip-row {
    display: flex;
    align-items: center;
  }
  .topbar, .pane-hdr, .assist-meta, .orca-meta, .r-top { justify-content: space-between; }
  .topbar {
    height: var(--bar);
    background: var(--paper);
    padding: 0 var(--pad);
    border-bottom: 1px solid var(--line);
  }
  .tabs { padding: 3px; border-radius: 13px; background: var(--soft); flex: none; }
  .tabs.single { padding: 0; background: transparent; }
  .tabs.single .tab-btn.active { background: var(--tint); color: var(--accent-text); cursor: default; }
  .tab-btn { height: 32px; padding: 0 12px; color: var(--muted); font-weight: 600; }
  .tab-btn .icon, .btn .icon, .chip .icon { margin-right: 5px; }
  .tab-btn.active, .btn-mic, .btn-send { background: var(--accent); color: var(--on-accent); }
  .tab-badge {
    background: var(--tint); color: var(--accent-text); min-width: 16px; padding: 0 4px;
    line-height: 16px; font-size: 11px; border-radius: 8px; margin-left: 5px;
  }
  .top-right { min-width: 0; margin-left: 8px; }
  .dot { flex: none; width: 7px; height: 7px; border-radius: 50%; background: #e2a136; margin-right: 6px; }
  .dot.ok { background: var(--online); box-shadow: 0 0 0 3px var(--ok-bg); }
  .dot.err, .dot.rec { background: #d74149; }
  .badge, .pane-sub, .target-name, .target-idx, .target-ws, .r-label, #camName, #orcaLast {
    white-space: nowrap; text-overflow: ellipsis; overflow: hidden;
  }
  .badge { font-size: 12px; color: var(--muted); margin-right: 6px; }
  .tbtn { height: 34px; min-width: 34px; background: var(--paper); margin-left: 2px; padding: 0 6px; }
  .tbtn .icon { width: 18px; height: 18px; }
  #ttsModeBtn { background: var(--soft); padding: 0 10px; font-size: 12px; margin-right: 5px; }
  #ttsModeBtn .icon { margin-right: 4px; color: var(--accent-text); }
  .page {
    display: none;
    width: 100%;
    max-width: 1340px;
    margin: auto;
    padding: var(--space);
    height: calc(100% - var(--bar));
    min-height: 254px;
    max-height: 820px;
  }
  .page.active { display: flex; }
  .col {
    display: flex;
    flex-direction: column;
    flex: 1 1 0;
    min-width: 0;
    background: var(--paper);
    border-radius: 16px;
    padding: var(--pad);
    box-shadow: 0 2px 8px rgba(83, 59, 35, .055);
    overflow-y: auto;
  }
  .col + .col { margin-left: var(--space); }
  .col > * { flex-shrink: 0; }
  .pane-hdr { margin-bottom: var(--space); }
  .pane-title { font-size: 15px; font-weight: 600; white-space: nowrap; }
  .pane-title .icon { color: var(--accent-text); margin-right: 6px; width: 18px; height: 18px; }
  .pane-sub { color: var(--muted); margin-left: 5px; font-size: 11px; }
  .mon-pills { display: flex; flex-wrap: wrap; margin: 0 -4px 2px 0; }
  .mpill {
    max-width: 100%; font-size: 11px; padding: 2px 6px; border-radius: 6px;
    margin: 0 4px 4px 0; background: var(--soft); color: var(--muted); overflow-wrap: break-word;
  }
  .mpill.ok { color: var(--ok); background: var(--ok-bg); }
  .pill { background: var(--tint); color: var(--accent-text); }
  .mpill.warn, .pill.pinned { background: var(--warn-bg); color: var(--warn); }
  .mpill.alert, .pill.offline { background: var(--alert-bg); color: var(--red); }
  .mon-rooms { display: flex; flex-grow: 1; flex-wrap: wrap; margin: -2px; }
  .mon-rooms:empty { flex-grow: 0; }
  .r-wrap { width: 33.333%; padding: 2px; flex-grow: 1; }
  .r-card {
    height: 100%; background: var(--tile); border-radius: 10px; padding: 6px 8px;
    display: flex; flex-direction: column; justify-content: center;
  }
  .r-label { font-size: 12px; font-weight: 500; }
  .r-top.long .r-label { font-size: 11px; }
  .r-top.long .icon { display: none; }
  .humidity { color: var(--muted); font-size: 11px; margin-left: 2px; white-space: nowrap; }
  .humidity .icon { width: 12px; height: 12px; color: var(--accent-text); vertical-align: -1px; }
  .r-val { font-size: 21px; font-weight: 600; line-height: 1.24; letter-spacing: -.5px; }
  .r-val small { margin-left: 2px; color: var(--accent-text); font-size: .65em; font-weight: 500; }
  .reading { display: flex; align-items: baseline; justify-content: space-between; flex-wrap: wrap; }
  .r-sub, .r-detail { color: var(--muted); font-size: 10px; line-height: 1.25; }
  .r-sub { white-space: nowrap; }
  .mon-extra {
    font-size: 11px; color: var(--muted); margin: 6px 0;
    overflow-x: auto; white-space: nowrap; min-height: 16px;
  }
  .cam-open {
    width: 100%; height: var(--control); padding: 0 12px;
    background: var(--soft); border: 1px solid var(--line);
  }
  .cam-open .icon { color: var(--accent-text); margin-right: 8px; }
  .cam-action { margin-left: auto; padding-left: 6px; color: var(--accent-text); font-size: 12px; }
  .cam-open .arrow { margin: 0 0 0 4px; width: 14px; }
  .mini-btn, .follow-btn, .suggest-send {
    border-radius: 8px; font-size: 12px; height: 30px; color: var(--accent-text); background: var(--tint);
  }
  .assist-box, .draft-box, .suggest-list { flex: 1 1 auto; overflow-y: auto; min-height: 85px; }
  .assist-box, .draft-box {
    border-radius: 12px; padding: 12px; font-size: 15px; line-height: 1.55;
    background: linear-gradient(145deg, var(--assist), var(--field));
  }
  .assist-box.idle { display: flex; flex-direction: column; align-items: center; text-align: center; }
  .wave { display: none; flex: none; width: 86px; height: 42px; margin: auto 0 9px; }
  .idle .wave { display: block; }
  .listening .idle .wave path { stroke: var(--red); }
  .listening .idle .assist-q, .listening .idle .assist-a { display: none; }
  .listening .idle::after { content: "正在聆听…"; margin-bottom: auto; font-size: 17px; }
  .assist-q { color: var(--accent-text); font-size: 13px; margin-bottom: 6px; word-break: break-all; }
  .assist-a { white-space: pre-wrap; word-break: break-word; }
  .idle .assist-q { font-weight: 600; font-size: 17px; margin-bottom: 3px; color: var(--ink); }
  .idle .assist-a { font-size: 12px; color: var(--muted); margin-bottom: auto; }
  .assist-meta, .orca-meta { color: var(--muted); font-size: 11px; margin-top: 8px; word-break: break-all; }
  .idle .assist-meta { width: 100%; justify-content: center; margin-top: 0; }
  #replayBtn:disabled { display: none; }
  #replayBtn { margin-left: 6px; }
  .chip-row { margin: var(--space) -2px 0; }
  .chip {
    flex: 1 1 0; padding: 0 2px; margin: 0 2px; border-radius: 9px;
    height: 34px; font-size: 12px; overflow: hidden;
  }
  .chip .icon { color: var(--accent-text); width: 15px; height: 15px; }
  .chip span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .ctrl-row { height: var(--control); }
  .txt-input { width: 0; height: 100%; flex: 1; }
  .btn { height: 100%; font-weight: 600; padding: 0 12px; }
  .ctrl-row > * + * { margin-left: 5px; }
  .btn-ask { background: var(--tint); color: var(--accent-text); width: var(--control); padding: 0; }
  .btn-ask .icon { margin: 0; width: 20px; height: 20px; }
  .btn-mic.recording { background: var(--red); color: var(--on-accent); }
  .btn-mic.recording .icon { display: none; }
  .btn-mic-big { flex: 1 1 auto; background: var(--tint); color: var(--accent-text); }
  .btn-send { flex: 1 0 auto; }
  .btn-clear { color: var(--muted); }
  .level-track { height: 3px; margin: 3px 0; overflow: hidden; border-radius: 2px; }
  .level-fill { width: 0; height: 100%; }
  .level-fill.rec { background: #ed555c; }
  .target-card {
    background: var(--target); border-radius: 12px; padding: 8px 10px; cursor: pointer; margin-bottom: var(--space);
  }
  .target-main, .suggest-body { flex: 1; min-width: 0; padding-right: 6px; }
  .pill { font-size: 11px; padding: 1px 5px; border-radius: 5px; margin-right: 5px; flex: none; }
  .target-idx, .target-ws { font-size: 11px; color: var(--muted); }
  .target-name { font-weight: 600; font-size: 14px; margin: 2px 0; }
  .follow-btn { background: var(--paper); margin-left: 4px; padding: 0 7px; }
  .follow-btn.active { background: var(--tint); box-shadow: inset 0 0 0 1px var(--accent-line); }
  .suggest-list { display: flex; flex-direction: column; }
  .suggest-card {
    padding: 7px 8px; margin-bottom: 5px; flex: 1 0 auto;
    border-radius: 11px; background: var(--soft);
  }
  .suggest-card:last-child { margin-bottom: 0; }
  .suggest-body { display: flex; align-items: flex-start; cursor: pointer; text-align: left; background: none; padding-left: 0; white-space: normal; }
  .suggest-num { color: var(--accent-text); font-weight: 600; margin-right: 8px; }
  .suggest-text { min-width: 0; word-break: break-word; }
  .suggest-send { background: var(--paper); border: 1px solid var(--accent-line); }
  .suggest-empty { margin: auto; text-align: center; padding: 10px; color: var(--muted); word-break: break-word; }
  .draft-box { width: 100%; resize: none; background: var(--field); }
  .orca-meta { margin-top: 0; }
  #orcaStatus { max-width: 70%; margin-right: 4px; }
  #orcaPromptRow { margin-bottom: var(--space); }
  .cam-overlay, .dim-overlay {
    display: none; position: fixed; left: 0; top: 0; right: 0; bottom: 0; background: black; z-index: 10;
    align-items: center; justify-content: center; flex-direction: column; color: #443d37;
  }
  .cam-overlay.show, .dim-overlay.show { display: flex; }
  .cam-overlay { background: #1d1b19; color: #fffcf6; }
  .cam-view { display: flex; flex: 1; width: 100%; min-height: 0; align-items: center; justify-content: center; }
  .cam-full { width: 100%; height: 100%; object-fit: contain; }
  .cam-tools {
    display: flex; width: 100%; align-items: center; padding: 8px 12px;
    background: #302b28; flex: none;
  }
  #camTime { flex: 1; font-size: 12px; color: #f2e9de; }
  .cam-tools button { height: 38px; margin-left: 8px; padding: 0 14px; background: #504943; }
  #camRefreshBtn { background: var(--accent); color: var(--on-accent); }
  .dim-hint { margin-top: 8px; font-size: 12px; }
  .dim-clock { font-size: 62px; font-weight: 500; letter-spacing: 2px; }
  @media (min-width: 820px) and (min-height: 440px) {
    :root { --pad: 16px; --space: 12px; --bar: 60px; --control: 46px; }
    .tab-btn, .tbtn, .chip { height: 39px; font-size: 14px; }
    .pane-title { font-size: 17px; }
    .pane-sub, .mon-extra, .mpill, .r-label, .humidity, .r-detail, .r-sub, .idle .assist-a,
    .target-idx, .target-ws, .orca-meta, .assist-meta { font-size: 13px; }
    .mpill { padding: 4px 8px; }
    .r-card { padding: 10px; }
    .r-val { font-size: 26px; }
    .mon-rooms { margin: -4px; }
    .r-wrap { padding: 4px; }
    .wave { width: 115px; height: 58px; }
    .idle .assist-q { font-size: 21px; }
    .assist-a, .draft-box, .target-name { font-size: 16px; }
    .suggest-body, .btn { font-size: 15px; }
    .suggest-card { flex-grow: 0; min-height: 64px; padding: 12px; }
    .mini-btn, .follow-btn, .suggest-send { height: 36px; padding: 0 12px; font-size: 13px; }
  }
  @media (max-width: 680px) {
    .tab-btn { padding: 0 8px; }
    .tbtn { padding: 0 4px; }
    #ttsModeBtn { padding: 0 6px; }
    .r-card { padding: 5px 6px; }
    .r-val { font-size: 19px; }
    .btn { padding: 0 9px; }
    .btn-ask { padding: 0; }
  }
  @media (min-width: 521px) and (max-width: 620px) {
    .tab-btn .icon, .chip .icon, .humidity .icon, .btn-send .icon { display: none; }
    .tab-btn { padding: 0 6px; }
    .r-label, .chip { font-size: 11px; }
    .r-val { font-size: 17px; }
    .r-card { padding: 4px; }
    .r-detail { letter-spacing: -.5px; }
  }
  @media (max-width: 520px) {
    :root { --control: 42px; }
    .topbar { height: auto; padding: 6px 8px 4px; flex-wrap: wrap; }
    .tabs { width: 100%; }
    .tabs.single { width: auto; }
    .tab-btn { flex: 1; font-size: 14px; }
    .tabs.single .tab-btn { flex: none; }
    .top-right { width: 100%; margin: 4px 0 0 4px; }
    .badge { margin-right: auto; padding-right: 3px; }
    .page { height: auto; max-height: none; flex-direction: column; }
    .col { flex: none; overflow: visible; }
    .col + .col { margin: var(--space) 0 0; }
    .mon-rooms { flex-grow: 0; }
    .assist-box { min-height: 112px; max-height: 240px; }
    .draft-box { min-height: 122px; }
    .suggest-list { max-height: 260px; }
    .suggest-card { min-height: 46px; }
    .wave { height: 32px; }
    .idle .assist-q { font-size: 16px; }
  }
  @media (max-width: 408px), (min-width: 521px) and (max-width: 557px) {
    #ttsModeBtn .icon { display: none; }
    .top-right .tbtn { margin-left: 0; }
    #ttsModeBtn { margin: 0 3px; }
  }
  @media (max-width: 350px) {
    #ttsModeBtn { font-size: 11px; padding: 0 3px; }
    .top-right .tbtn { min-width: 32px; }
    .badge { font-size: 11px; }
    .humidity .icon { display: none; }
    .r-card { padding: 4px; }
    .r-val { font-size: 17px; }
  }
  @media (min-width: 521px) and (max-height: 380px), (max-width: 520px) and (max-height: 680px) {
    :root { --space: 6px; --pad: 8px; --bar: 46px; }
    .pane-hdr { margin-bottom: 5px; }
    .pane-title { font-size: 14px; }
    .r-card { padding-top: 4px; padding-bottom: 4px; }
    .mpill { padding: 2px 5px; line-height: 15px; }
    .mon-extra { margin: 4px 0; }
    .chip { height: 32px; }
    .target-card { padding: 6px 8px; }
    .suggest-card { padding: 6px; }
    .assist-box { padding: 8px; }
  }
  @media (max-width: 520px) and (max-height: 680px) {
    .assist-box { min-height: 94px; }
    .wave { margin-bottom: 4px; height: 26px; }
  }
  @media (min-width: 521px) and (max-height: 342px) {
    :root { --pad: 6px; --space: 5px; --bar: 43px; }
    .r-card { padding-top: 3px; padding-bottom: 3px; }
    .r-val { font-size: 17px; }
    .mpill { margin-bottom: 3px; padding: 1px 5px; }
    .mon-extra { margin: 3px 0; }
    .r-card { padding-left: 4px; padding-right: 4px; }
    .wave { height: 24px; margin-bottom: 4px; }
    .idle .assist-q { font-size: 15px; }
  }
</style>
</head>
<body>
  <div class="topbar">
    <div class="__TABS_CLASS__">
      <button type="button" id="tabHaBtn" class="tab-btn active"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 10 12 3l9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z"/></svg>HA 家居</button>
      <button type="button" id="tabOrcaBtn" class="tab-btn" style="__ORCA_DISPLAY__"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 4h14q3 0 3 3v10q0 3-3 3H5q-3 0-3-3V7q0-3 3-3ZM6 9l3 3-3 3m6 0h5"/></svg>Orca 遥控<span id="suggestTabBadge" class="tab-badge" style="display:none;">0</span></button>
    </div>
    <div class="top-right">
      <span id="topDot" class="dot"></span>
      <span id="topBadge" class="badge">连接中</span>
      <button type="button" id="ttsModeBtn" class="tbtn"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 9h4l5-4v14l-5-4H3ZM16 9q3 3 0 6m3-9q6 6 0 12"/></svg><span id="ttsModeBtnLabel">播报 · 手机</span></button>
""" + _THEME_BUTTON + r"""
      <button type="button" id="dimBtn" class="tbtn" aria-label="暗屏" title="暗屏"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M20.8 14A9 9 0 0 1 10 3.2 9 9 0 1 0 20.8 14Z"/></svg></button>
      <button type="button" id="fsBtn" class="tbtn" aria-label="全屏" title="全屏"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 9V4h5m8 0h5v5M3 15v5h5m8 0h5v-5"/></svg></button>
      <button type="button" id="refreshBtn" class="tbtn" aria-label="刷新" title="刷新"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 5v5h-5M20 10a8.3 8.3 0 1 0 0 5"/></svg></button>
    </div>
  </div>

  <div id="pageHa" class="page active">
    <div class="col ha-left">
      <div class="pane-hdr">
        <span class="pane-title"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 19C0 5 14 7 21 3c0 11-2 19-15 16M3 21l12-10"/></svg>全屋概览</span>
        <span id="monTime" class="pane-sub">同步中</span>
      </div>
      <div id="monPills" class="mon-pills"></div>
      <div id="monRooms" class="mon-rooms"></div>
      <div id="monExtra" class="mon-extra">亮灯与状态同步中...</div>
      <button type="button" id="camOpenBtn" class="cam-open" aria-haspopup="dialog" aria-controls="camOverlay" style="display:none;">
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="2" y="6" width="14" height="12" rx="3"/><path d="m16 10 6-3v10l-6-3"/></svg>
        <span id="camName">门口摄像机</span>
        <span class="cam-action">查看快照</span>
        <svg class="icon arrow" viewBox="0 0 24 24" aria-hidden="true"><path d="m9 5 7 7-7 7"/></svg>
      </button>
    </div>
    <div class="col ha-right">
      <div class="pane-hdr">
        <span class="pane-title"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 11v2m4-6v10m5-14v18m5-14v10m4-6v2"/></svg>语音助手</span>
        <span id="haMicHint" class="pane-sub">Mac 麦克风</span>
      </div>
      <div id="assistBox" class="assist-box idle">
        <svg class="wave" viewBox="0 0 100 48" fill="none" stroke-width="6" stroke-linecap="round" aria-hidden="true">
          <path stroke="#edb99a" d="M5 22v4m90-4v4M15 18v12m70-12v12"/>
          <path stroke="#df8e69" d="M25 13v22m50-22v22M35 17v14m30-14v14"/>
          <path stroke="#cc6946" d="M45 5v38m10-33v28"/>
        </svg>
        <div id="haQuery" class="assist-q">想了解家里的什么？</div>
        <div id="haReply" class="assist-a" aria-live="polite">选择快捷问题，或直接语音提问</div>
        <div class="assist-meta">
          <span id="haMeta" role="status"></span>
          <button type="button" id="replayBtn" class="mini-btn" disabled>重播语音</button>
        </div>
        <audio id="haAudio" preload="auto" style="display:none;"></audio>
      </div>
      <div id="haQuickRow" class="chip-row">
        <button type="button" class="chip compact" data-q="0"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 14V5a3 3 0 0 1 6 0v9a5 5 0 1 1-6 0ZM12 10v8m6-12h2m-2 4h2"/></svg><span>室内温度</span></button>
        <button type="button" class="chip compact" data-q="1"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 18c0-4-4-4-4-9a7 7 0 0 1 14 0c0 5-4 5-4 9ZM10 21h4"/></svg><span>亮灯情况</span></button>
        <button type="button" class="chip compact" data-q="2"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 10 12 3l9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z"/></svg><span>家居概况</span></button>
      </div>
      <div class="level-track"><div id="haMicLevelBar" class="level-fill"></div></div>
      <div class="ctrl-row">
        <input id="haInput" type="text" class="txt-input" aria-label="输入问题" placeholder="输入问题…" autocomplete="off">
        <button type="button" id="haAskBtn" class="btn btn-ask" aria-label="发送问题" title="发送问题"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 4l18 8-18 8 2-8ZM5 12h9"/></svg></button>
        <button type="button" id="haMicBtn" class="btn btn-mic"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5a3 3 0 1 1 6 0v7a3 3 0 1 1-6 0ZM5 10v2a7 7 0 0 0 14 0v-2M12 19v3m-3 0h6"/></svg><span id="haMicBtnLabel">语音提问</span></button>
      </div>
    </div>
  </div>

  <div id="pageOrca" class="page" style="__ORCA_DISPLAY__">
    <div class="col orca-left">
      <div class="pane-hdr">
        <span class="pane-title"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4h10a5 5 0 0 1 5 5v5a5 5 0 0 1-5 5h-7l-6 3v-4a5 5 0 0 1-2-4V9a5 5 0 0 1 5-5ZM7 10h10M7 14h6"/></svg>会话与建议</span>
        <span id="suggestStatusLabel" class="pane-sub">等待连接</span>
      </div>
      <div id="orcaTargetCard" class="target-card">
        <div class="target-main">
          <div class="target-top">
            <span id="orcaPill" class="pill suggest">Suggest</span>
            <span id="orcaIdx" class="target-idx">等待连接</span>
          </div>
          <div id="orcaTargetName" class="target-name">等待连接 Orca...</div>
          <div id="orcaTargetWs" class="target-ws">点击此卡片可轮换会话</div>
        </div>
        <div class="target-actions">
          <button type="button" id="orcaFollowBtn" class="follow-btn" style="display:none;">跟随</button>
          <button type="button" id="suggestRefreshBtn" class="follow-btn">重测</button>
        </div>
      </div>
      <div id="suggestList" class="suggest-list">
        <div class="suggest-empty">正在读取 Local Suggest 的三条下句建议...</div>
      </div>
    </div>

    <div class="col orca-right">
      <div class="pane-hdr">
        <span class="pane-title"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 13v5q0 3-3 3H6q-3 0-3-3V7q0-3 3-3h5M9 15l1-4 9-9 3 3-9 9Z"/></svg>语音草稿</span>
        <span id="orcaMicHint" class="pane-sub">Mac 麦克风</span>
      </div>
      <textarea id="orcaDraft" class="draft-box" aria-label="Orca 草稿" placeholder="输入草稿，或点「说话」开始听写…"></textarea>
      <div class="level-track"><div id="micLevelBar" class="level-fill"></div></div>
      <div class="orca-meta">
        <span id="orcaStatus" role="status">待命</span>
        <span id="orcaLast">未发送</span>
      </div>
      <div id="orcaPromptRow" class="chip-row">
        <button type="button" class="chip compact" data-prompt="继续">继续</button>
        <button type="button" class="chip compact" data-prompt="先给方案别改代码">先给方案</button>
        <button type="button" class="chip compact" data-prompt="总结本次改动">总结改动</button>
      </div>
      <div class="ctrl-row">
        <button type="button" id="orcaMicBtn" class="btn btn-mic btn-mic-big"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5a3 3 0 1 1 6 0v7a3 3 0 1 1-6 0ZM5 10v2a7 7 0 0 0 14 0v-2M12 19v3m-3 0h6"/></svg><span id="orcaMicBtnLabel">说话</span></button>
        <button type="button" id="orcaSendBtn" class="btn btn-send"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 4l18 8-18 8 2-8ZM5 12h9"/></svg>发送</button>
        <button type="button" id="orcaClearBtn" class="btn btn-clear">清空</button>
      </div>
    </div>
  </div>

  <div id="dimOverlay" class="dim-overlay">
    <div id="dimClock" class="dim-clock">00:00</div>
    <div class="dim-hint">轻触任意位置唤醒</div>
  </div>

  <div id="camOverlay" class="cam-overlay" role="dialog" aria-modal="true" aria-labelledby="camName">
    <div id="camView" class="cam-view">
      <img id="camFullImg" class="cam-full" alt="摄像头快照" hidden>
    </div>
    <div class="cam-tools">
      <span id="camTime" role="status"></span>
      <button type="button" id="camRefreshBtn">重新抓拍</button>
      <button type="button" id="camCloseBtn">关闭</button>
    </div>
  </div>

<script>
(function () {
  var ORCA_ENABLED = __ORCA_ENABLED__;
  var SILENT_WAV = "data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";
  var PLAYBACK_KEY = "desk-console-playback";
  var activePage = "ha";
  var haSeq = -1;
  var haInitialized = false;
  var monSeq = -1;
  var activeCamId = "";
  var haConnected = false;
  var haSourceType = "";
  var orcaSeq = -1;
  var suggestSeq = -1;
  var lastClipId = "";
  var audioUnlocked = false;
  var currentPlayback = "browser";
  try {
    var savedMode = window.localStorage.getItem(PLAYBACK_KEY);
    if (savedMode === "browser" || savedMode === "mac" || savedMode === "off") {
      currentPlayback = savedMode;
    }
  } catch (e) {}
  var haQuickQueries = __INITIAL_QUICK_QUERIES__;
  var orcaFollowFocus = true;
  var orcaOffline = true;
  var lastOrcaData = null;
  var lastSuggestData = null;
  var draftDirty = false;
  var draftEditing = false;
  var lastServerDraft = "";
  var micState = "idle";
  var micTarget = "ha";
  var lastHandledMicSession = "";
  var micTimer = null;

  function byId(id) {
    return document.getElementById(id);
  }

  function unlockAudio() {
    if (audioUnlocked) return;
    var el = byId("haAudio");
    if (!el) return;
    if (el.src && el.src.indexOf("/api/desk/tts/") !== -1 && !el.paused) {
      audioUnlocked = true;
      return;
    }
    var prevSrc = el.getAttribute("src") || "";
    try {
      el.src = SILENT_WAV;
      var p = el.play();
      if (p && p.then) {
        p.then(function () {
          audioUnlocked = true;
          if (prevSrc) el.src = prevSrc;
        })["catch"](function () {
          if (prevSrc) el.src = prevSrc;
        });
      } else {
        audioUnlocked = true;
        if (prevSrc) el.src = prevSrc;
      }
    } catch (e) {
      if (prevSrc) el.src = prevSrc;
    }
  }

  function xhrJson(method, url, payload, timeoutMs, cb) {
    var xhr = new XMLHttpRequest();
    xhr.open(method, url, true);
    xhr.timeout = timeoutMs || 8000;
    if (payload !== null && payload !== undefined) {
      xhr.setRequestHeader("Content-Type", "application/json; charset=utf-8");
    }
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) return;
      var status = xhr.status || 0;
      if (status === 304) {
        cb(null, 304, null);
        return;
      }
      var data = null;
      if (xhr.responseText) {
        try {
          data = JSON.parse(xhr.responseText);
        } catch (e) {
          data = null;
        }
      }
      if (status >= 200 && status < 300) {
        cb(null, status, data);
      } else {
        var msg = (data && (data.error || data.detail)) ? (data.error || data.detail) : ("HTTP " + status);
        cb(msg, status, data);
      }
    };
    xhr.ontimeout = function () {
      cb("请求超时", 0, null);
    };
    xhr.onerror = function () {
      cb("网络连接失败", 0, null);
    };
    if (payload !== null && payload !== undefined) {
      xhr.send(JSON.stringify(payload));
    } else {
      xhr.send(null);
    }
  }

  function pad2(n) {
    return (n < 10 ? "0" : "") + n;
  }

  function updateClock() {
    var d = new Date();
    byId("dimClock").textContent = pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  function renderTopBar() {
    var dot = byId("topDot");
    var badge = byId("topBadge");
    if (micState === "recording") {
      dot.className = "dot rec";
    } else if (activePage === "ha") {
      dot.className = haConnected ? "dot ok" : "dot err";
    } else {
      var orcaOk = (!orcaOffline) || (lastSuggestData && lastSuggestData.available);
      dot.className = orcaOk ? "dot ok" : "dot err";
    }

    if (activePage === "ha") {
      badge.textContent = haSourceType === "mock" ? "Mock" : (haConnected ? "HA在线" : "HA离线");
      byId("ttsModeBtn").style.display = "";
    } else {
      var label = "Orca离线";
      if (lastSuggestData && lastSuggestData.available) {
        label = lastSuggestData.workspaceName || "Orca在线";
        if (lastSuggestData.contextPercent !== null && lastSuggestData.contextPercent !== undefined) {
          label += " · " + lastSuggestData.contextPercent + "%";
        }
      } else if (!orcaOffline) {
        label = "Orca在线";
      }
      badge.textContent = label;
      byId("ttsModeBtn").style.display = "none";
    }
    if (micState === "recording") badge.textContent = "录音中";
  }

  function switchPage(page, pushHash) {
    activePage = (ORCA_ENABLED && page === "orca") ? "orca" : "ha";
    if (activePage !== "ha") closeCamera();
    byId("tabHaBtn").className = (activePage === "ha") ? "tab-btn active" : "tab-btn";
    byId("tabOrcaBtn").className = (activePage === "orca") ? "tab-btn active" : "tab-btn";
    byId("pageHa").className = (activePage === "ha") ? "page active" : "page";
    byId("pageOrca").className = (activePage === "orca") ? "page active" : "page";
    byId("tabHaBtn").setAttribute("aria-pressed", activePage === "ha");
    byId("tabOrcaBtn").setAttribute("aria-pressed", activePage === "orca");
    if (pushHash && ORCA_ENABLED) {
      window.location.hash = "#" + activePage;
    }
    renderTopBar();
  }

  function renderPlaybackBtn() {
    var label = "静音";
    if (currentPlayback === "browser") label = "手机";
    else if (currentPlayback === "mac") label = "Mac";
    byId("ttsModeBtnLabel").textContent = "播报 · " + label;
  }

  function syncQuickButtons() {
    var qBtns = byId("haQuickRow").getElementsByTagName("button");
    var i;
    for (i = 0; i < qBtns.length; i++) {
      var item = haQuickQueries[i];
      if (item && item.label) {
        qBtns[i].style.display = "";
        var span = qBtns[i].getElementsByTagName("span")[0];
        if (span) span.textContent = item.label;
      } else {
        qBtns[i].style.display = "none";
      }
    }
  }

  function statusLabel(status) {
    var labels = {
      idle: "待命",
      listening: "聆听中",
      recording: "聆听中",
      transcribing: "识别中",
      thinking: "思考中",
      synthesizing: "合成中",
      playing: "播报中",
      done: "已回复",
      error: "出错了"
    };
    return labels[status || "idle"] || status;
  }

  function renderHa(data) {
    if (!data) return;
    if (data.seq !== undefined) haSeq = data.seq;
    haConnected = !!data.connected;
    haSourceType = data.source_type || "";
    var a = data.assist || {};
    renderPlaybackBtn();
    renderTopBar();

    var idle = !a.query && (!a.status || a.status === "idle");
    byId("assistBox").className = idle ? "assist-box idle" : "assist-box";
    byId("haQuery").textContent = idle ? "想了解家里的什么？" : (a.query || "语音提问");
    byId("haReply").textContent = idle ? "选择快捷问题，或直接语音提问" : (a.full_reply || a.reply || "");
    var meta = idle ? "" : statusLabel(a.status) + (a.updated_at ? (" · " + a.updated_at) : "");
    if (a.tts_error) meta += "  TTS:" + a.tts_error;
    byId("haMeta").textContent = meta;

    if (data.quick_queries && data.quick_queries.length > 0) {
      haQuickQueries = data.quick_queries;
      syncQuickButtons();
    }

    var audioEl = byId("haAudio");
    var replayBtn = byId("replayBtn");
    var clipId = a.tts_clip_id || "";
    var clipUrl = a.tts_url || (clipId ? ("/api/desk/tts/" + encodeURIComponent(clipId)) : "");
    if (clipId && clipUrl) {
      replayBtn.disabled = false;
      if (!haInitialized) {
        lastClipId = clipId;
        audioEl.src = clipUrl;
      } else if (clipId !== lastClipId) {
        lastClipId = clipId;
        audioEl.src = clipUrl;
        if (currentPlayback === "browser") {
          try {
            var p = audioEl.play();
            if (p && p["catch"]) p["catch"](function () {});
          } catch (e) {}
        }
      }
    } else if (!lastClipId) {
      replayBtn.disabled = true;
    }
    haInitialized = true;
  }

  function addMonPill(container, text, cls) {
    var span = document.createElement("span");
    span.className = "mpill" + (cls ? (" " + cls) : "");
    span.textContent = text;
    container.appendChild(span);
  }

  function closeCamera() {
    var overlay = byId("camOverlay");
    if (overlay.className.indexOf("show") === -1) return;
    overlay.className = "cam-overlay";
    var img = byId("camFullImg");
    img.hidden = true;
    img.removeAttribute("src");
    if (activePage === "ha" && !document.hidden) byId("camOpenBtn").focus();
  }

  function requestCameraSnapshot() {
    if (!activeCamId || activePage !== "ha" || document.hidden) return;
    byId("camOverlay").className = "cam-overlay show";
    byId("camCloseBtn").focus();
    byId("camTime").textContent = "正在抓拍…";
    byId("camRefreshBtn").disabled = true;
    var img = byId("camFullImg");
    img.hidden = true;
    img.src = "/api/desk/camera/" + encodeURIComponent(activeCamId) + "?t=" + Date.now();
  }

  function renderMonitor(data) {
    if (!data) return;
    if (data.seq !== undefined) monSeq = data.seq;
    byId("monTime").textContent = data.ok === false ? "同步失败" : (data.updated_at || "同步中");

    var pills = byId("monPills");
    pills.innerHTML = "";
    if (data.weather) addMonPill(pills, data.weather, "info");

    var lights = data.lights || { on: 0, total: 0, names: [] };
    if (lights.total) addMonPill(pills, "亮灯 " + lights.on + "/" + lights.total, lights.on > 0 ? "warn" : "ok");

    var doors = data.doors || { open_count: 0, total: 0, open_names: [] };
    if (doors.total > 0) {
      if (doors.open_count > 0) {
        addMonPill(pills, "门窗开:" + (doors.open_names || []).join(","), "alert");
      } else {
        addMonPill(pills, "门窗全闭", "ok");
      }
    }

    var occ = data.occupancy || [];
    var oi;
    for (oi = 0; oi < occ.length; oi++) {
      if (occ[oi].present) {
        addMonPill(pills, occ[oi].label + "有人", "info");
      }
    }

    var covers = data.covers || [];
    if (covers.length > 0) {
      var cParts = [];
      var ci;
      for (ci = 0; ci < covers.length; ci++) {
        var stZh = covers[ci].state === "open" ? "开" : (covers[ci].state === "closed" ? "关" : covers[ci].state);
        cParts.push(covers[ci].label.slice(0, 2) + stZh);
      }
      addMonPill(pills, "窗帘 " + cParts.join("/"), "");
    }

    if (data.climate) {
      var clZh = data.climate.state === "off" ? "关" : data.climate.state;
      addMonPill(pills, data.climate.label + " " + clZh, data.climate.state === "off" ? "" : "warn");
    }

    var roomsEl = byId("monRooms");
    roomsEl.innerHTML = "";
    var rooms = data.rooms || [];
    var ri;
    for (ri = 0; ri < rooms.length && ri < 6; ri++) {
      var r = rooms[ri] || {};
      var wrap = document.createElement("div");
      wrap.className = "r-wrap";
      var card = document.createElement("div");
      card.className = "r-card";
      var top = document.createElement("div");
      top.className = (r.label || "").length > 3 ? "r-top long" : "r-top";
      var rl = document.createElement("span");
      rl.className = "r-label";
      rl.textContent = r.label || "--";
      top.appendChild(rl);
      if (r.hum) {
        var humidity = document.createElement("span");
        humidity.className = "humidity";
        humidity.innerHTML = '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3C10 7 5 11 5 15a7 7 0 0 0 14 0c0-4-5-8-7-12Z"/></svg>';
        humidity.appendChild(document.createTextNode(r.hum));
        humidity.setAttribute("aria-label", "湿度 " + r.hum);
        top.appendChild(humidity);
      }
      card.appendChild(top);
      var reading = document.createElement("div");
      reading.className = "reading";
      var rv = document.createElement("span");
      rv.className = "r-val";
      rv.textContent = (r.temp || "--").replace(/°C$/, "");
      if (/°C$/.test(r.temp)) {
        var unit = document.createElement("small");
        unit.textContent = "°C";
        rv.appendChild(unit);
      }
      reading.appendChild(rv);
      card.appendChild(reading);
      if (r.sub) {
        var rs = document.createElement("div");
        rs.textContent = r.sub.replace(/ \/ /g, "/");
        if (r.sub.length <= 2) {
          rs.className = "r-sub";
          reading.appendChild(rs);
        } else {
          rs.className = "r-detail";
          card.appendChild(rs);
        }
      }
      wrap.appendChild(card);
      roomsEl.appendChild(wrap);
    }

    var extraParts = [];
    if (lights.names && lights.names.length > 0) {
      extraParts.push("开灯: " + lights.names.join("、"));
    } else if (lights.total) {
      extraParts.push("照明灯全关");
    }
    if (data.traffic) extraParts.push("流量 " + data.traffic);
    var playing = data.playing_media || [];
    if (playing.length > 0) {
      extraParts.push("播放: " + playing[0].name);
    }
    byId("monExtra").textContent = extraParts.join("  ·  ") || (data.ok === false ? "暂时无法同步家居状态" : "暂无照明和媒体状态");

    var camera = data.cameras && data.cameras[0];
    var nextCamId = camera ? camera.entity_id : "";
    if (activeCamId !== nextCamId) closeCamera();
    activeCamId = nextCamId;
    byId("camOpenBtn").style.display = activeCamId ? "flex" : "none";
    byId("camName").textContent = activeCamId ? (camera.name || activeCamId) : "";
  }

  function pollMonitor(force) {
    var url = force ? "/api/desk/monitor?refresh=1" : ("/api/desk/monitor?since=" + monSeq);
    xhrJson("GET", url, null, 8000, function (err, status, data) {
      if (err || status === 304 || !data) return;
      renderMonitor(data);
    });
  }

  function pollHa(force) {
    var audioFlag = (currentPlayback === "browser") ? "1" : "0";
    var url = force
      ? ("/api/desk/ha/state?refresh=1&audio=" + audioFlag)
      : ("/api/desk/ha/state?since=" + haSeq + "&audio=" + audioFlag);
    xhrJson("GET", url, null, 6000, function (err, status, data) {
      if (err || status === 304 || !data) return;
      renderHa(data);
    });
  }

  function renderTargetCard() {
    var pill = byId("orcaPill");
    var followBtn = byId("orcaFollowBtn");
    var idxEl = byId("orcaIdx");
    var nameEl = byId("orcaTargetName");
    var wsEl = byId("orcaTargetWs");

    if (!orcaOffline && lastOrcaData) {
      orcaFollowFocus = lastOrcaData.followFocus !== false;
      pill.className = orcaFollowFocus ? "pill" : "pill pinned";
      pill.textContent = orcaFollowFocus ? "跟随" : "锁定";
      followBtn.style.display = "inline-block";
      followBtn.className = orcaFollowFocus ? "follow-btn active" : "follow-btn";
      var t = lastOrcaData.target;
      if (t) {
        var kindTxt = t.kind === "chat" ? "Chat" : "Term";
        idxEl.textContent = kindTxt + " " + (lastOrcaData.targetIndex || 1) + "/" + (lastOrcaData.targetCycleCount || 1) + " · 点击切换";
        nameEl.textContent = t.name || t.id;
        wsEl.textContent = (t.workspace || "") + (t.agentState ? (" · " + statusLabel(t.agentState)) : "");
      } else {
        idxEl.textContent = "0/0";
        nameEl.textContent = "未发现可用会话";
        wsEl.textContent = "请先在 Orca 打开项目";
      }
      return;
    }

    followBtn.style.display = "none";
    if (lastSuggestData && lastSuggestData.available) {
      var sessions = lastSuggestData.sessions || [];
      var activeLabel = "当前会话";
      var activeIdx = 0;
      var i;
      for (i = 0; i < sessions.length; i++) {
        if (sessions[i].active || sessions[i].orcaSessionId === lastSuggestData.activeSessionId) {
          activeLabel = sessions[i].label || activeLabel;
          activeIdx = i + 1;
          break;
        }
      }
      pill.className = "pill suggest";
      pill.textContent = "Suggest";
      idxEl.textContent = sessions.length > 0 ? ("会话 " + activeIdx + "/" + sessions.length + " · 点击切换") : "当前工作区";
      nameEl.textContent = activeLabel;
      var wsParts = [];
      if (lastSuggestData.workspaceName) wsParts.push(lastSuggestData.workspaceName);
      if (lastSuggestData.branch) wsParts.push(lastSuggestData.branch);
      if (lastSuggestData.contextPercent !== null && lastSuggestData.contextPercent !== undefined) {
        wsParts.push("上下文 " + lastSuggestData.contextPercent + "%");
      }
      wsEl.textContent = wsParts.join(" · ") || "已直连 Local Suggest";
      return;
    }

    pill.className = "pill offline";
    pill.textContent = "离线";
    idxEl.textContent = "等待连接";
    nameEl.textContent = "Orca 插件未就绪";
    wsEl.textContent = "请确认 Orca 正在运行";
  }

  function renderOrca(data) {
    if (!data) return;
    lastOrcaData = data;
    orcaOffline = !!data.offline;
    if (!orcaOffline) {
      orcaSeq = data.seq;
      var srvDraft = data.draft || "";
      if (!draftEditing && !draftDirty && srvDraft !== lastServerDraft) {
        byId("orcaDraft").value = srvDraft;
        lastServerDraft = srvDraft;
      } else if (srvDraft !== lastServerDraft && !draftEditing && !byId("orcaDraft").value) {
        byId("orcaDraft").value = srvDraft;
        lastServerDraft = srvDraft;
      }
      var stText = statusLabel(data.status);
      if (data.error) stText = data.error;
      byId("orcaStatus").textContent = stText;
      byId("orcaLast").textContent = data.lastSent ? ("已发:" + String(data.lastSent).slice(0, 12)) : "未发送";
    }
    renderTargetCard();
    renderTopBar();
  }

  function sendDirectText(text) {
    if (!ORCA_ENABLED) return;
    var clean = String(text || "").replace(/^\s+|\s+$/g, "");
    if (!clean) return;
    byId("orcaStatus").textContent = "正在发送...";
    xhrJson("POST", "/api/desk/orca/send", { text: clean }, 15000, function (err, status, data) {
      if (err || (data && data.ok === false)) {
        byId("orcaStatus").textContent = err || (data && data.error) || "发送失败";
        return;
      }
      draftDirty = false;
      byId("orcaDraft").value = "";
      lastServerDraft = "";
      byId("orcaLast").textContent = "已发:" + clean.slice(0, 12);
      byId("orcaStatus").textContent = (data && data.message) ? data.message : "已发送";
      if (data && data.state) renderOrca(data.state);
      if (data && data.suggest) renderSuggest(data.suggest);
    });
  }

  function renderSuggest(data) {
    if (!data) return;
    lastSuggestData = data;
    if (data.seq !== undefined) suggestSeq = data.seq;

    var items = data.suggestions || [];
    var badge = byId("suggestTabBadge");
    if (items.length > 0 && ORCA_ENABLED) {
      badge.style.display = "inline-block";
      badge.textContent = String(items.length);
    } else {
      badge.style.display = "none";
    }

    var stMap = {
      idle: "待命",
      working: "AI 回复中",
      loading: "预测中...",
      ready: "已就绪",
      error: "预测异常"
    };
    var stLabel = data.available ? (stMap[data.status] || data.status || "在线") : "离线";
    if (data.model && data.available) stLabel = data.model + " · " + stLabel;
    byId("suggestStatusLabel").textContent = stLabel;

    var listEl = byId("suggestList");
    listEl.innerHTML = "";
    if (!data.available) {
      var offDiv = document.createElement("div");
      offDiv.className = "suggest-empty";
      offDiv.textContent = data.error || "Local Suggest 未连接";
      listEl.appendChild(offDiv);
    } else if (items.length === 0) {
      var emptyDiv = document.createElement("div");
      emptyDiv.className = "suggest-empty";
      if (data.status === "working") {
        emptyDiv.textContent = "AI 正在回复，结束后自动生成三条下句建议";
      } else if (data.status === "loading") {
        emptyDiv.textContent = "正在生成三条下句建议，请稍候...";
      } else if (data.notice) {
        emptyDiv.textContent = data.notice;
      } else {
        emptyDiv.textContent = "暂无预测，点击右上「重测」立即生成";
      }
      listEl.appendChild(emptyDiv);
    } else {
      var i;
      for (i = 0; i < items.length && i < 3; i++) {
        (function (idx, text) {
          var card = document.createElement("div");
          card.className = "suggest-card";
          var body = document.createElement("button");
          body.type = "button";
          body.className = "suggest-body";
          var num = document.createElement("span");
          num.className = "suggest-num";
          num.textContent = String(idx + 1);
          var txtEl = document.createElement("div");
          txtEl.className = "suggest-text";
          txtEl.textContent = text;
          body.appendChild(num);
          body.appendChild(txtEl);
          body.onclick = function () {
            byId("orcaDraft").value = text;
            draftDirty = true;
            byId("orcaStatus").textContent = "已填入建议 " + (idx + 1);
          };
          var sbtn = document.createElement("button");
          sbtn.type = "button";
          sbtn.className = "suggest-send";
          sbtn.textContent = "直发";
          sbtn.onclick = function () {
            sbtn.disabled = true;
            sendDirectText(text);
          };
          card.appendChild(body);
          card.appendChild(sbtn);
          listEl.appendChild(card);
        })(i, items[i]);
      }
    }

    var qp = data.quickPrompts || [];
    if (qp.length > 0) {
      var row = byId("orcaPromptRow");
      row.innerHTML = "";
      var k;
      for (k = 0; k < qp.length && k < 4; k++) {
        (function (pText) {
          var b = document.createElement("button");
          b.type = "button";
          b.className = "chip compact";
          var promptLabel = document.createElement("span");
          promptLabel.textContent = pText;
          b.appendChild(promptLabel);
          b.onclick = function () {
            byId("orcaDraft").value = pText;
            draftDirty = true;
            byId("orcaStatus").textContent = "已填入快捷指令";
          };
          row.appendChild(b);
        })(qp[k]);
      }
    }

    renderTargetCard();
    renderTopBar();
  }

  function pollOrca(force) {
    if (!ORCA_ENABLED) return;
    var url = (force || orcaOffline) ? "/api/desk/orca/state" : ("/api/desk/orca/state?since=" + orcaSeq);
    xhrJson("GET", url, null, 5000, function (err, status, data) {
      if (err || status === 304 || !data) return;
      renderOrca(data);
    });
  }

  function pollSuggest(force) {
    if (!ORCA_ENABLED) return;
    var url = force ? "/api/desk/suggest/state?refresh=1" : ("/api/desk/suggest/state?since=" + suggestSeq);
    xhrJson("GET", url, null, 8000, function (err, status, data) {
      if (err || status === 304 || !data) return;
      renderSuggest(data);
    });
  }

  function sendHaQuery(text) {
    unlockAudio();
    var clean = String(text || "").replace(/^\s+|\s+$/g, "");
    if (!clean) return;
    byId("haAskBtn").disabled = true;
    byId("assistBox").className = "assist-box";
    byId("assistBox").scrollTop = 0;
    byId("haQuery").textContent = clean;
    byId("haReply").textContent = "正在询问 HA Assist...";
    byId("haMeta").textContent = "思考中";
    xhrJson(
      "POST",
      "/api/desk/ha/assist",
      { text: clean, language: "zh-CN", playback: currentPlayback },
      75000,
      function (err, status, data) {
        byId("haAskBtn").disabled = false;
        if (err) {
          byId("haMeta").textContent = "失败：" + err;
          return;
        }
        if (data && data.state) renderHa(data.state);
        else pollHa(false);
      }
    );
  }

  function renderMicUi(st) {
    var prevState = micState;
    micState = st.state || "idle";
    micTarget = st.target || "ha";
    var sec = Math.floor((st.elapsed_ms || 0) / 1000);
    var lvl = st.level || 0;
    var pageHaEl = byId("pageHa");
    var isHaRec = (micState === "recording" && micTarget === "ha");
    if (isHaRec) {
      pageHaEl.className = (activePage === "ha") ? "page active listening" : "page listening";
    } else {
      pageHaEl.className = (activePage === "ha") ? "page active" : "page";
    }
    var orcaBar = byId("micLevelBar");
    var haBar = byId("haMicLevelBar");
    if (isHaRec) {
      haBar.style.width = lvl + "%";
      haBar.className = "level-fill rec";
      orcaBar.style.width = "0%";
      orcaBar.className = "level-fill";
    } else if (micState === "recording") {
      orcaBar.style.width = lvl + "%";
      orcaBar.className = "level-fill rec";
      haBar.style.width = "0%";
      haBar.className = "level-fill";
    } else {
      haBar.style.width = "0%";
      haBar.className = "level-fill";
      orcaBar.style.width = "0%";
      orcaBar.className = "level-fill";
    }

    var haMic = byId("haMicBtn");
    var orcaMic = byId("orcaMicBtn");
    var orcaHint = byId("orcaMicHint");
    var haHint = byId("haMicHint");

    if (micState === "recording") {
      if (micTarget === "ha") {
        haMic.className = "btn btn-mic recording";
        byId("haMicBtnLabel").textContent = "停止 " + sec + "s";
        orcaMic.disabled = true;
        haHint.textContent = st.speech_detected ? "说话中(停顿自动停)" : "等待说话...";
      } else {
        orcaMic.className = "btn btn-mic btn-mic-big recording";
        byId("orcaMicBtnLabel").textContent = "停止 " + sec + "s";
        haMic.disabled = true;
        orcaHint.textContent = st.speech_detected ? "说话中(停顿自动停)" : "等待说话...";
      }
    } else if (micState === "transcribing" || micState === "thinking" || micState === "synthesizing") {
      haMic.disabled = true;
      orcaMic.disabled = true;
      haMic.className = "btn btn-mic";
      orcaMic.className = "btn btn-mic btn-mic-big";
      if (micTarget === "ha") {
        byId("haMicBtnLabel").textContent = statusLabel(micState);
        haHint.textContent = "HA " + statusLabel(micState) + "...";
      } else {
        byId("orcaMicBtnLabel").textContent = "识别中";
        orcaHint.textContent = "ASR 识别中...";
      }
    } else {
      haMic.disabled = false;
      orcaMic.disabled = false;
      haMic.className = "btn btn-mic";
      byId("haMicBtnLabel").textContent = "语音提问";
      orcaMic.className = "btn btn-mic btn-mic-big";
      byId("orcaMicBtnLabel").textContent = "说话";
      haHint.textContent = "Mac 麦克风";
      orcaHint.textContent = "Mac 麦克风";
      if (prevState === "recording" || prevState === "transcribing" || prevState === "thinking") pollHa(false);
    }

    renderTopBar();

    if (st.session_id && st.session_id !== lastHandledMicSession) {
      if (micState === "done" || micState === "playing") {
        lastHandledMicSession = st.session_id;
        if (micTarget === "orca" && st.text) {
          byId("orcaDraft").value = st.text;
          draftDirty = false;
          lastServerDraft = st.text;
          byId("orcaStatus").textContent = "已识别：" + st.text;
          pollOrca(true);
        } else if (micTarget === "ha") {
          pollHa(false);
        }
      } else if (micState === "error") {
        lastHandledMicSession = st.session_id;
        if (micTarget === "ha") byId("haMeta").textContent = st.error || "语音失败";
        else byId("orcaStatus").textContent = st.error || "语音失败";
      }
    }
  }

  function stopMicPoll() {
    if (micTimer) {
      clearInterval(micTimer);
      micTimer = null;
    }
  }

  function startMicPoll() {
    stopMicPoll();
    micTimer = setInterval(function () {
      xhrJson("GET", "/api/desk/mic/status", null, 3000, function (err, status, data) {
        if (err || !data) return;
        renderMicUi(data);
        if (
          data.state !== "recording" &&
          data.state !== "transcribing" &&
          data.state !== "thinking" &&
          data.state !== "synthesizing"
        ) {
          stopMicPoll();
        }
      });
    }, 300);
  }

  function toggleMic(target) {
    if (target === "ha") unlockAudio();
    if (target === "orca" && !ORCA_ENABLED) return;
    if (micState === "recording") {
      xhrJson("POST", "/api/desk/mic/stop", {}, 4000, function (err, status, data) {
        if (!err && data && data.status) renderMicUi(data.status);
      });
      return;
    }
    if (micState === "transcribing" || micState === "thinking" || micState === "synthesizing") return;
    xhrJson(
      "POST",
      "/api/desk/mic/start",
      { target: target, playback: currentPlayback },
      5000,
      function (err, status, data) {
        if (err) {
          if (target === "ha") byId("haMeta").textContent = err;
          else byId("orcaStatus").textContent = err;
          return;
        }
        if (data && data.status) renderMicUi(data.status);
        startMicPoll();
      }
    );
  }

  function sendOrcaDraft() {
    if (!ORCA_ENABLED) return;
    var box = byId("orcaDraft");
    var txt = String(box.value || "").replace(/^\s+|\s+$/g, "");
    if (!txt) {
      byId("orcaStatus").textContent = "草稿为空";
      return;
    }
    byId("orcaSendBtn").disabled = true;
    xhrJson("POST", "/api/desk/orca/send", { text: txt }, 15000, function (err, status, data) {
      byId("orcaSendBtn").disabled = false;
      if (err || (data && data.ok === false)) {
        byId("orcaStatus").textContent = err || (data && data.error) || "发送失败";
        return;
      }
      draftDirty = false;
      if (data && data.ok) {
        box.value = "";
        lastServerDraft = "";
        byId("orcaLast").textContent = "已发:" + txt.slice(0, 12);
        byId("orcaStatus").textContent = (data && data.message) ? data.message : "已发送";
      }
      if (data && data.state) renderOrca(data.state);
      if (data && data.suggest) renderSuggest(data.suggest);
      else if (orcaOffline) pollSuggest(false);
      else pollOrca(true);
    });
  }

  byId("tabHaBtn").onclick = function () { switchPage("ha", true); };
  byId("tabOrcaBtn").onclick = function () { switchPage("orca", true); };

  byId("haAskBtn").onclick = function () {
    var inp = byId("haInput");
    var val = inp.value;
    inp.value = "";
    sendHaQuery(val);
  };
  byId("haInput").onkeydown = function (e) {
    var ev = e || window.event;
    if (ev.keyCode === 13) {
      var val = this.value;
      this.value = "";
      sendHaQuery(val);
    }
  };
  byId("haMicBtn").onclick = function () { toggleMic("ha"); };
  byId("replayBtn").onclick = function () {
    var a = byId("haAudio");
    if (a.src) {
      try {
        a.currentTime = 0;
        var p = a.play();
        if (p && p["catch"]) p["catch"](function () {});
      } catch (e) {}
    }
  };

  syncQuickButtons();
  var haChips = byId("haQuickRow").getElementsByTagName("button");
  var qi;
  for (qi = 0; qi < haChips.length; qi++) {
    haChips[qi].onclick = function () {
      var idx = parseInt(this.getAttribute("data-q"), 10);
      var item = haQuickQueries[idx];
      if (item && item.text) sendHaQuery(item.text);
    };
  }

  byId("orcaTargetCard").onclick = function () {
    if (!ORCA_ENABLED) return;
    xhrJson("POST", "/api/desk/orca/target/next", {}, 8000, function (err, status, data) {
      if (err) { byId("orcaStatus").textContent = err; return; }
      if (data && data.state) renderOrca(data.state);
      if (data && data.suggest) renderSuggest(data.suggest);
    });
  };
  byId("orcaFollowBtn").onclick = function (e) {
    var ev = e || window.event;
    if (ev && ev.stopPropagation) ev.stopPropagation();
    if (ev) ev.cancelBubble = true;
    if (!ORCA_ENABLED || orcaOffline) return;
    xhrJson("POST", "/api/desk/orca/target/follow", { enabled: true }, 5000, function (err, status, data) {
      if (err) { byId("orcaStatus").textContent = err; return; }
      if (data && data.state) renderOrca(data.state);
    });
  };
  byId("suggestRefreshBtn").onclick = function (e) {
    var ev = e || window.event;
    if (ev && ev.stopPropagation) ev.stopPropagation();
    if (ev) ev.cancelBubble = true;
    if (!ORCA_ENABLED) return;
    var btn = byId("suggestRefreshBtn");
    btn.disabled = true;
    btn.textContent = "生成中";
    xhrJson("POST", "/api/desk/suggest/refresh", {}, 25000, function (err, status, data) {
      btn.disabled = false;
      btn.textContent = "重测";
      if (err) { byId("orcaStatus").textContent = err; return; }
      if (data && data.state) renderSuggest(data.state);
    });
  };

  var draftEl = byId("orcaDraft");
  draftEl.onfocus = function () { draftEditing = true; };
  draftEl.onblur = function () { draftEditing = false; };
  draftEl.oninput = function () { draftDirty = true; };

  var promptBtns = document.querySelectorAll("[data-prompt]");
  var pi;
  for (pi = 0; pi < promptBtns.length; pi++) {
    promptBtns[pi].onclick = function () {
      var txt = this.getAttribute("data-prompt") || "";
      draftEl.value = txt;
      draftDirty = true;
      byId("orcaStatus").textContent = "已填入草稿";
    };
  }

  byId("orcaMicBtn").onclick = function () { toggleMic("orca"); };
  byId("orcaSendBtn").onclick = sendOrcaDraft;
  byId("orcaClearBtn").onclick = function () {
    draftEl.value = "";
    draftDirty = false;
    lastServerDraft = "";
    if (ORCA_ENABLED && !orcaOffline) {
      xhrJson("POST", "/api/desk/orca/clear", {}, 4000, function (err, status, data) {
        if (!err && data && data.state) renderOrca(data.state);
      });
    } else {
      byId("orcaStatus").textContent = "已清空";
    }
  };

  byId("ttsModeBtn").onclick = function () {
    var next = "off";
    if (currentPlayback === "browser") next = "mac";
    else if (currentPlayback === "mac") next = "off";
    else next = "browser";
    currentPlayback = next;
    try { window.localStorage.setItem(PLAYBACK_KEY, next); } catch (e) {}
    if (next === "browser") unlockAudio();
    renderPlaybackBtn();
    xhrJson("POST", "/api/desk/ha/playback", { mode: next }, 5000, function () {});
  };

  byId("dimBtn").onclick = function () {
    updateClock();
    closeCamera();
    byId("dimOverlay").className = "dim-overlay show";
  };
  byId("dimOverlay").onclick = function () {
    byId("dimOverlay").className = "dim-overlay";
  };
  byId("camOpenBtn").onclick = requestCameraSnapshot;
  byId("camRefreshBtn").onclick = requestCameraSnapshot;
  byId("camCloseBtn").onclick = closeCamera;
  byId("camView").onclick = closeCamera;
  byId("camFullImg").onload = function () {
    if (!this.hasAttribute("src")) return;
    this.hidden = false;
    var d = new Date();
    byId("camTime").textContent = "快照 · " + pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
    byId("camRefreshBtn").disabled = false;
  };
  byId("camFullImg").onerror = function () {
    if (!this.hasAttribute("src")) return;
    byId("camTime").textContent = "抓拍失败，请重试";
    byId("camRefreshBtn").disabled = false;
  };
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) closeCamera();
  });
  document.addEventListener("keydown", function (e) {
    if (e.keyCode === 27) closeCamera();
  });

  byId("fsBtn").onclick = function () {
    var docEl = document.documentElement;
    var isFs = document.fullscreenElement || document.webkitFullscreenElement;
    if (!isFs) {
      if (docEl.requestFullscreen) docEl.requestFullscreen();
      else if (docEl.webkitRequestFullscreen) docEl.webkitRequestFullscreen();
    } else {
      if (document.exitFullscreen) document.exitFullscreen();
      else if (document.webkitExitFullscreen) document.webkitExitFullscreen();
    }
  };

  byId("refreshBtn").onclick = function () {
    pollHa(true);
    pollMonitor(true);
    if (ORCA_ENABLED) {
      pollOrca(true);
      pollSuggest(true);
    }
  };

  renderPlaybackBtn();
  var initHash = String(window.location.hash || "").toLowerCase();
  switchPage(ORCA_ENABLED && initHash === "#orca" ? "orca" : "ha", false);
  window.onhashchange = function () {
    var h = String(window.location.hash || "").toLowerCase();
    if (h === "#orca" || h === "#ha") switchPage(h.slice(1), false);
  };

  updateClock();
  setInterval(updateClock, 15000);
  pollHa(false);
  pollMonitor(false);
  setInterval(function () { pollHa(false); }, 2000);
  setInterval(function () { pollMonitor(false); }, 10000);
  if (ORCA_ENABLED) {
    pollOrca(true);
    pollSuggest(false);
    setInterval(function () { pollOrca(false); }, 2000);
    setInterval(function () { pollSuggest(false); }, 2000);
  }
})();
</script>
</body>
</html>
"""


def render_desk_console_html(
    *,
    orca_enabled: bool = False,
    quick_queries: list[dict[str, str]] | None = None,
) -> str:
    """Render the /desk HTML page with optional Orca tab and quick queries."""
    qq: list[dict[str, Any]] = list(quick_queries) if quick_queries else list(DEFAULT_QUICK_QUERIES)
    qq_json = json.dumps(qq, ensure_ascii=False).replace("</", "<\\/")
    return (
        _CONSOLE_HTML_TEMPLATE
        .replace("__PAGE_TITLE__", "HA + Orca 桌面台" if orca_enabled else "HA 桌面台")
        .replace("__TABS_CLASS__", "tabs" if orca_enabled else "tabs single")
        .replace("__ORCA_DISPLAY__", "" if orca_enabled else "display:none;")
        .replace("__ORCA_ENABLED__", "true" if orca_enabled else "false")
        .replace("__INITIAL_QUICK_QUERIES__", qq_json)
    )
