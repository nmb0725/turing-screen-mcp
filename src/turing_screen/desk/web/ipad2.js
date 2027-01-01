/* Strict ES5 standalone client for /desk/ipad2 (iPad 2, iOS 9.3.5 UIWebView). */
(function () {
  var CFG = window.__IPAD2_CONFIG__ || {};
  var ORCA_ENABLED = !!CFG.orcaEnabled;
  var PREF_KEY = "desk-ipad2-prefs";
  var FONT_STEPS = [15, 17, 19, 21];
  var WIDTH_STEPS = [3, 6, 10];
  var WIDTH_LABELS = ["细", "中", "粗"];
  var MAX_CANVAS_EDGE = 1024;
  var POST_IDLE_WAIT_MS = 30000;
  var POST_SEND_POLL_MS = 3000;
  var AUTO_SYNC_IDLE_MS = 8000;
  var AUTO_SYNC_ERR_MS = 20000;
  var MIC_POLL_MS = 450;
  var RAIL_PULL_SHOW_PX = 14;
  var RAIL_PULL_TRIGGER_PX = 55;
  var THEME_MOON_PATH = "M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z";
  var THEME_SUN_PATH = "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4";
  var DEFAULT_PLACEHOLDER = "输入回复，或点 + 添加图片…";
  var BLANK_GIF_URI = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";

  var State = {
    envs: [{ id: "local", name: "本机", short_label: "本机", is_local: true }],
    activeEnv: "local",
    activeEnvLabel: "本机",
    envGen: 0,
    localConvId: "",
    convs: [],
    railFilter: "all",
    railPullBusy: false,
    railPullTimer: null,
    activeConvId: "",
    activeMeta: null,
    initialDetailSent: false,
    fontIdx: 1,
    dark: false,
    railOpen: true,
    rightRailOpen: true,
    topCollapsed: false,
    messages: [],
    nextBefore: "",
    hasMore: false,
    totalMessages: 0,
    latestKey: "",
    syncKey: "",
    loadedEarlier: false,
    autoSyncTimer: null,
    autoSyncInFlight: false,
    hasUnreadInCurrent: false,
    listSeenTs: 0,
    globalActivityAt: 0,
    lastConvsRefreshTs: 0,
    otherUpdatedCount: 0,
    updatedConvMap: {},
    lastSyncTimeLabel: "",
    syncErr: false,
    isWorkingNow: false,
    sqliteCtxPct: null,
    suggestCtxPct: null,
    suggestCtxAction: null,
    suggestSessionId: "",
    suggestions: [],
    suggIdx: 0,
    suggestPollTimer: null,
    suggestSyncGen: 0,
    compactArmed: false,
    compactBusy: false,
    compactArmTimer: null,
    clearArmed: false,
    clearBusy: false,
    clearArmTimer: null,
    tidyArmed: false,
    tidyBusy: false,
    tidyArmTimer: null,
    drOpen: false,
    drBusy: false,
    drAgent: "",
    drEffort: "",
    hpOpen: false,
    hpBusy: false,
    hpPrompts: [],
    hpPickedIdx: -1,
    hpAutoSwitch: true,
    hpLoadGen: 0,
    micJobId: "",
    micGen: 0,
    micPhase: "idle",
    micSec: 0,
    micPollTimer: null,
    micSecTimer: null,
    postPollTimer: null,
    postPollGen: 0,
    postPollStartMs: 0,
    postBaselineKey: "",
    postSawWorking: false,
    postWatchMuted: false,
    showBotBtn: false,
    statusTimer: null,
    mkOpen: false,
    mkImg: null,
    mkRotation: 0,
    mkColor: "#d93025",
    mkWidthIdx: 1,
    mkStrokes: [],
    mkCurrent: null,
    mkDrawing: false,
    mkBusy: false,
    mvOpen: false,
    mvGen: 0,
    mvScrollMode: false,
    mvIsGif: false,
    mvCanToggle: false
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function trim(s) {
    return String(s || "").replace(/^\s+|\s+$/g, "");
  }

  function escHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function nowHHMM() {
    var d = new Date();
    var h = d.getHours();
    var m = d.getMinutes();
    return (h < 10 ? "0" : "") + h + ":" + (m < 10 ? "0" : "") + m;
  }

  function isPageHidden() {
    return !!(document.hidden || document.webkitHidden);
  }

  function isNarrow() {
    return (window.innerWidth || document.documentElement.clientWidth || 1024) <= 820;
  }

  function isNearBottom(reader, threshold) {
    return (reader.scrollHeight - reader.scrollTop - reader.clientHeight) < (threshold || 90);
  }

  function loadPrefs() {
    try {
      var raw = window.localStorage.getItem(PREF_KEY);
      if (!raw) return;
      var p = JSON.parse(raw);
      if (!p || typeof p !== "object") return;
      if (typeof p.activeConvId === "string") {
        State.activeConvId = p.activeConvId;
        State.localConvId = p.activeConvId;
      }
      if (typeof p.fontIdx === "number" && p.fontIdx >= 0 && p.fontIdx < FONT_STEPS.length) {
        State.fontIdx = p.fontIdx;
      }
      if (typeof p.dark === "boolean") State.dark = p.dark;
      if (typeof p.railOpen === "boolean") State.railOpen = p.railOpen;
      if (typeof p.rightRailOpen === "boolean") State.rightRailOpen = p.rightRailOpen;
      if (typeof p.topCollapsed === "boolean") State.topCollapsed = p.topCollapsed;
    } catch (e) {}
  }

  function savePrefs() {
    try {
      window.localStorage.setItem(PREF_KEY, JSON.stringify({
        activeConvId: State.localConvId,
        fontIdx: State.fontIdx,
        dark: State.dark,
        railOpen: State.railOpen,
        rightRailOpen: State.rightRailOpen,
        topCollapsed: State.topCollapsed
      }));
    } catch (e) {}
  }

  function xhrJson(method, url, payload, timeoutMs, cb) {
    var xhr = new XMLHttpRequest();
    xhr.open(method, url, true);
    xhr.timeout = timeoutMs || 10000;
    if (payload !== null && payload !== undefined) {
      xhr.setRequestHeader("Content-Type", "application/json; charset=utf-8");
    }
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) return;
      var status = xhr.status || 0;
      var data = null;
      if (xhr.responseText) {
        try { data = JSON.parse(xhr.responseText); } catch (e) { data = null; }
      }
      if (status >= 200 && status < 300) {
        cb(null, status, data);
      } else {
        var msg = (data && (data.error || data.detail)) ? (data.error || data.detail) : ("HTTP " + status);
        cb(msg, status, data);
      }
    };
    xhr.ontimeout = function () { cb("请求超时", 0, null); };
    xhr.onerror = function () { cb("网络连接失败", 0, null); };
    xhr.send((payload !== null && payload !== undefined) ? JSON.stringify(payload) : null);
  }

  function showInlineStatus(msg, isErr) {
    var el = byId("inlineStatus");
    if (!el) return;
    el.textContent = msg;
    el.className = "inline-status show" + (isErr ? " err" : "");
    if (State.statusTimer) clearTimeout(State.statusTimer);
    State.statusTimer = setTimeout(function () {
      el.className = "inline-status";
    }, isErr ? 2600 : 1800);
  }

  function setStrip(mode, text, btnLabel, onBtn) {
    var strip = byId("statusStrip");
    var txtEl = byId("statusText");
    var btnEl = byId("stripBtn");
    if (!strip || !txtEl || !btnEl) return;
    if (mode === "idle") {
      strip.className = "status-strip";
      btnEl.style.display = "none";
      btnEl.onclick = null;
      return;
    }
    strip.className = "status-strip show " + mode;
    txtEl.textContent = text || "";
    if (btnLabel) {
      btnEl.textContent = btnLabel;
      btnEl.style.display = "inline-block";
      btnEl.onclick = onBtn || null;
    } else {
      btnEl.style.display = "none";
      btnEl.onclick = null;
    }
  }

  function syncBodyClass() {
    var cls = [];
    if (State.dark) cls.push("dark");
    if (State.topCollapsed) cls.push("top-collapsed");
    document.body.className = cls.join(" ");
  }

  function applyTheme() {
    syncBodyClass();
    var iconPath = byId("themeIconPath");
    var tBtn = byId("themeBtn");
    if (iconPath) iconPath.setAttribute("d", State.dark ? THEME_SUN_PATH : THEME_MOON_PATH);
    if (tBtn) tBtn.title = State.dark ? "切换浅色" : "切换暗色";
  }

  function applyFont() {
    var sz = FONT_STEPS[State.fontIdx] || 17;
    byId("msgStream").style.fontSize = sz + "px";
    byId("fontDecBtn").disabled = State.fontIdx <= 0;
    byId("fontIncBtn").disabled = State.fontIdx >= FONT_STEPS.length - 1;
  }

  function renderLeftBadge() {
    var badge = byId("leftRailBadge");
    if (!badge) return;
    if (!State.railOpen && State.otherUpdatedCount > 0) {
      badge.textContent = State.otherUpdatedCount > 9 ? "9+" : String(State.otherUpdatedCount);
      badge.className = "hbadge show";
    } else {
      badge.className = "hbadge";
    }
  }

  function renderBotControls() {
    var botBtn = byId("botBtn");
    var rightBadge = byId("rightRailBadge");
    if (botBtn) {
      if (State.hasUnreadInCurrent) {
        botBtn.className = "rbtn bot-new";
        botBtn.title = "有新回复，一键到底";
      } else if (State.showBotBtn) {
        botBtn.className = "rbtn";
        botBtn.title = "一键到底";
      } else {
        botBtn.className = "rbtn bot-dim";
        botBtn.title = "已在底部";
      }
    }
    if (rightBadge) {
      rightBadge.className = (!State.rightRailOpen && State.hasUnreadInCurrent)
        ? "hbadge dot-only show"
        : "hbadge dot-only";
    }
  }

  function renderStreamFoot() {
    var el = byId("streamFoot");
    if (!el) return;
    if (!ORCA_ENABLED || !State.activeConvId || !State.messages.length) {
      el.className = "stream-foot";
      return;
    }
    var ts = State.lastSyncTimeLabel || nowHHMM();
    var envPrefix = isRemoteEnv() ? ("远端 " + escHtml(State.activeEnvLabel) + " · ") : "";
    if (State.syncErr) {
      el.className = "stream-foot show err";
      el.innerHTML = '<span><span class="foot-dot"></span>' + envPrefix + '同步连接中断，20 秒后自动重试</span><span>' + escHtml(ts) + '</span>';
    } else if (State.isWorkingNow) {
      el.className = "stream-foot show live";
      el.innerHTML = '<span><span class="foot-dot"></span>' + envPrefix + 'AI 正在运行 · 每 3 秒自动同步（无需手动刷新）</span><span>' + escHtml(ts) + '</span>';
    } else if (State.otherUpdatedCount > 0) {
      el.className = "stream-foot show other";
      el.innerHTML = '<span><span class="foot-dot"></span>另有 ' + State.otherUpdatedCount + ' 个会话有新消息 · 点左侧耳标查看</span><span>' + escHtml(ts) + '</span>';
    } else {
      el.className = "stream-foot show";
      el.innerHTML = '<span><span class="foot-dot"></span>' + envPrefix + '已同步 ' + escHtml(ts) + ' · 无需手动下拉刷新</span><span>8 秒静音检测</span>';
    }
  }

  function applyRail() {
    var handle = byId("leftRailHandle");
    byId("rail").className = "rail" + (State.railOpen ? "" : " collapsed");
    byId("railMask").className = "rail-mask" + (State.railOpen ? " show" : "");
    if (handle) handle.className = "edge-handle left" + (State.railOpen ? "" : " closed");
    renderLeftBadge();
  }

  function applyRightRail() {
    var handle = byId("rightRailHandle");
    byId("rightRail").className = "right-rail" + (State.rightRailOpen ? "" : " collapsed");
    if (handle) handle.className = "edge-handle right" + (State.rightRailOpen ? "" : " closed");
    renderBotControls();
  }

  function setRailOpen(open) {
    State.railOpen = !!open;
    savePrefs();
    applyRail();
    if (State.railOpen && State.otherUpdatedCount > 0) {
      loadConvs(true);
      State.listSeenTs = Math.max(State.listSeenTs, State.globalActivityAt);
      State.lastConvsRefreshTs = State.globalActivityAt;
      State.otherUpdatedCount = 0;
      renderLeftBadge();
      renderStreamFoot();
    }
  }

  function setRightRailOpen(open) {
    State.rightRailOpen = !!open;
    savePrefs();
    applyRightRail();
  }

  function setTopCollapsed(collapsed) {
    State.topCollapsed = !!collapsed;
    savePrefs();
    syncBodyClass();
  }

  function setTag(id, text, cls) {
    var el = byId(id);
    if (!el) return;
    if (text) {
      el.textContent = text;
      el.className = "tag " + cls;
      el.style.display = "inline-block";
    } else {
      el.style.display = "none";
    }
  }

  function effectiveCtxPct() {
    if (State.sqliteCtxPct !== null && State.sqliteCtxPct !== undefined) return State.sqliteCtxPct;
    if (State.suggestCtxPct !== null && State.suggestCtxPct !== undefined) return State.suggestCtxPct;
    return null;
  }

  function resetCompactArm() {
    State.compactArmed = false;
    if (State.compactArmTimer) {
      clearTimeout(State.compactArmTimer);
      State.compactArmTimer = null;
    }
    renderActionButtons();
  }

  function isRemoteEnv() {
    return State.activeEnv !== "local";
  }

  function findEnv(envId) {
    var i;
    for (i = 0; i < State.envs.length; i++) {
      if (State.envs[i].id === envId) return State.envs[i];
    }
    return null;
  }

  function envLabelFor(envId) {
    var id = envId || State.activeEnv || "local";
    var cur = findEnv(id);
    if (cur) return cur.short_label || cur.name || cur.id;
    return id === "local" ? "本机" : id;
  }

  function envQueryPart() {
    return isRemoteEnv() ? ("&env=" + encodeURIComponent(State.activeEnv)) : "";
  }

  function renderEnvBar() {
    var wrap = byId("railEnvs");
    if (!wrap) return;
    if (!ORCA_ENABLED || !State.envs || State.envs.length <= 1) {
      wrap.style.display = "none";
      wrap.innerHTML = "";
      return;
    }
    wrap.style.display = "";
    var parts = [];
    var i;
    for (i = 0; i < State.envs.length; i++) {
      var e = State.envs[i];
      var isAct = (e.id === State.activeEnv);
      var cls = "env-btn" + (e.is_local ? "" : " remote") + (isAct ? " active" : "");
      parts.push(
        '<button type="button" class="' + cls + '" data-env="' + escHtml(e.id) + '" title="' + escHtml(e.name || e.id) + '">' +
          escHtml(e.short_label || e.name || e.id) +
        '</button>'
      );
    }
    wrap.innerHTML = parts.join("");
    var btns = wrap.querySelectorAll("[data-env]");
    for (i = 0; i < btns.length; i++) {
      btns[i].onclick = function () {
        selectEnv(this.getAttribute("data-env"));
      };
    }
  }

  function loadEnvs(force) {
    if (!ORCA_ENABLED) return;
    var url = "/api/desk/orca/environments" + (force ? "?refresh=1" : "");
    xhrJson("GET", url, null, 8000, function (err, status, data) {
      if (err || !data || !data.ok || !data.environments || !data.environments.length) return;
      State.envs = data.environments;
      State.activeEnvLabel = envLabelFor(State.activeEnv);
      renderEnvBar();
      renderInfoBar();
    });
  }

  function selectEnv(envId) {
    var nextEnv = envId || "local";
    if (nextEnv === State.activeEnv) return;
    State.envGen += 1;
    stopPostPoll();
    stopAutoSync();
    clearSuggestPoll();
    resetAllActionArms();
    if (State.mkOpen) closeMarkup();
    if (State.mvOpen) closeMediaViewer();
    if (State.drOpen) closeDeepReviewModal();
    if (State.hpOpen) closeHelperModal();
    State.activeEnv = nextEnv;
    State.activeEnvLabel = envLabelFor(nextEnv);
    State.activeConvId = "";
    State.activeMeta = null;
    State.convs = [];
    State.messages = [];
    State.nextBefore = "";
    State.hasMore = false;
    State.totalMessages = 0;
    State.latestKey = "";
    State.syncKey = "";
    State.loadedEarlier = false;
    State.hasUnreadInCurrent = false;
    State.isWorkingNow = false;
    State.syncErr = false;
    State.otherUpdatedCount = 0;
    State.updatedConvMap = {};
    State.sqliteCtxPct = null;
    State.suggestCtxPct = null;
    State.suggestCtxAction = null;
    State.suggestSessionId = "";
    State.suggestions = [];
    State.suggIdx = 0;
    State.initialDetailSent = false;
    renderEnvBar();
    renderInfoBar();
    syncReplyControls();
    renderBotControls();
    renderStreamFoot();
    byId("convList").innerHTML = '<div class="rail-empty">正在连接 ' + escHtml(State.activeEnvLabel) + '…</div>';
    byId("msgStream").innerHTML = '<div class="empty-note">正在读取会话…</div>';
    loadConvs(true, false);
  }

  function renderActionButtons() {
    var remote = isRemoteEnv();
    var compactBtn = byId("compactBtn");
    if (compactBtn) {
      if (State.compactBusy) {
        compactBtn.disabled = true;
        compactBtn.textContent = "压缩中…";
        compactBtn.className = "compact-btn";
      } else {
        compactBtn.disabled = !State.activeConvId || remote;
        compactBtn.title = remote ? "远端会话暂不支持" : "两步确认压缩当前会话上下文";
        var pct = effectiveCtxPct();
        var high = (pct !== null && pct >= 65);
        var label = (State.suggestCtxAction && State.suggestCtxAction.label) ? State.suggestCtxAction.label : "压缩";
        var confirmLabel = (State.suggestCtxAction && State.suggestCtxAction.confirmLabel) ? State.suggestCtxAction.confirmLabel : "确认压缩?";
        if (State.compactArmed) {
          compactBtn.textContent = confirmLabel;
          compactBtn.className = "compact-btn armed";
        } else {
          compactBtn.textContent = high ? (label + "!") : label;
          compactBtn.className = high ? "compact-btn warn" : "compact-btn";
        }
      }
    }
    var clearBtn = byId("clearBtn");
    if (clearBtn) {
      if (State.clearBusy) {
        clearBtn.disabled = true;
        clearBtn.textContent = "清空中…";
        clearBtn.className = "clear-btn";
      } else {
        clearBtn.disabled = !State.activeConvId || remote;
        clearBtn.title = remote ? "远端会话暂不支持" : "两步确认发送 /clear 清空当前会话上下文";
        clearBtn.textContent = State.clearArmed ? "确认清空?" : "清空";
        clearBtn.className = State.clearArmed ? "clear-btn armed" : "clear-btn";
      }
    }
    var tidyBtn = byId("tidyBtn");
    if (tidyBtn) {
      if (State.tidyBusy) {
        tidyBtn.disabled = true;
        tidyBtn.textContent = "…";
        tidyBtn.className = "rbtn skill";
      } else {
        tidyBtn.disabled = !State.activeConvId || State.drBusy || State.hpBusy || remote;
        tidyBtn.title = remote ? "远端会话暂不支持" : "两步确认触发 tidy 轻重整当前改动";
        tidyBtn.textContent = State.tidyArmed ? "确认" : "TD";
        tidyBtn.className = State.tidyArmed ? "rbtn skill armed" : "rbtn skill";
      }
    }
    var drBtn = byId("deepReviewBtn");
    if (drBtn) {
      drBtn.disabled = !State.activeConvId || State.drBusy || State.hpBusy || remote;
      drBtn.title = remote ? "远端会话暂不支持" : "新开独立会话执行 deep-review 深度审查";
      drBtn.textContent = State.drBusy ? "…" : "DR";
    }
    var hpBtn = byId("helperBtn");
    if (hpBtn) {
      hpBtn.disabled = !State.activeConvId || State.hpBusy || State.drBusy || remote;
      hpBtn.title = remote ? "远端会话暂不支持" : "轻量助手（同步 orca-suggest 快捷指令）";
      hpBtn.textContent = State.hpBusy ? "…" : "LT";
    }
    var photoBtn = byId("photoBtn");
    if (photoBtn) {
      photoBtn.disabled = remote;
      photoBtn.title = remote ? "远端会话暂不支持" : "拍照或选图";
    }
  }

  function resetClearArm() {
    State.clearArmed = false;
    if (State.clearArmTimer) {
      clearTimeout(State.clearArmTimer);
      State.clearArmTimer = null;
    }
    renderActionButtons();
  }

  function resetTidyArm(clearStrip) {
    var wasArmed = State.tidyArmed;
    State.tidyArmed = false;
    if (State.tidyArmTimer) {
      clearTimeout(State.tidyArmTimer);
      State.tidyArmTimer = null;
    }
    renderActionButtons();
    if (clearStrip && wasArmed) {
      setStrip("idle", "");
    }
  }

  function resetAllActionArms() {
    resetCompactArm();
    resetClearArm();
    resetTidyArm(true);
  }

  function renderInfoBar() {
    var m = State.activeMeta;
    var pullTab = byId("topExpandBtn");
    var envTxt = isRemoteEnv() ? ("远端 " + (State.activeEnvLabel || State.activeEnv)) : "";
    setTag("tagEnv", envTxt, "env");
    if (!m) {
      byId("topTitle").textContent = ORCA_ENABLED ? "选择左侧会话" : "Orca 远程插件未启用";
      setTag("tagEngine", "", "engine");
      setTag("tagModel", "", "model");
      setTag("tagEffort", "", "effort");
      setTag("tagCtx", "", "ctx-ok");
      if (pullTab) {
        pullTab.textContent = "▼";
        pullTab.className = "top-pull-tab ctx-ok";
      }
      byId("msgCountTxt").textContent = "0 条";
      byId("earlierBtn").style.display = "none";
      renderActionButtons();
      return;
    }
    var titleText = (m.workspace && m.title && m.workspace !== m.title)
      ? (m.workspace + " · " + m.title)
      : (m.title || m.workspace || m.id);
    byId("topTitle").textContent = titleText;
    setTag("tagEngine", m.agent || "", "engine");
    setTag("tagModel", m.model_label || "", "model");
    setTag("tagEffort", m.effort_label || "", "effort");
    var pct = effectiveCtxPct();
    if (pct !== null) {
      var ctxCls = pct >= 65 ? "ctx-warn" : "ctx-ok";
      setTag("tagCtx", "上下文 " + pct + "%", ctxCls);
      if (pullTab) {
        pullTab.textContent = "▼ " + pct + "%";
        pullTab.className = "top-pull-tab " + ctxCls;
      }
    } else {
      setTag("tagCtx", "", "ctx-ok");
      if (pullTab) {
        pullTab.textContent = "▼";
        pullTab.className = "top-pull-tab ctx-ok";
      }
    }
    byId("msgCountTxt").textContent = (State.totalMessages || State.messages.length) + " 条";
    byId("earlierBtn").style.display = State.hasMore ? "inline-block" : "none";
    renderActionButtons();
  }

  function findConv(sid) {
    var i;
    for (i = 0; i < State.convs.length; i++) {
      if (State.convs[i].id === sid) return State.convs[i];
    }
    return null;
  }

  function metaFromConv(sid, data, conv) {
    return {
      id: sid,
      agent: (data && data.agent) || (conv ? conv.agent : "Agent"),
      workspace: (data && data.workspace) || (conv ? conv.workspace : ""),
      title: (data && data.title) || (conv ? conv.title : sid),
      model_label: (data && data.model_label) || (conv ? conv.model_label : ""),
      effort_label: (data && data.effort_label) || (conv ? conv.effort_label : "")
    };
  }

  function renderRail() {
    var listEl = byId("convList");
    var filtered = [];
    var i;
    for (i = 0; i < State.convs.length; i++) {
      var c = State.convs[i];
      if (State.railFilter === "waiting" && c.state !== "waiting") continue;
      if (State.railFilter === "working" && c.state !== "working") continue;
      filtered.push(c);
    }
    byId("railTitle").textContent = "最近会话 (" + filtered.length + ")";
    if (!ORCA_ENABLED) {
      listEl.innerHTML = '<div class="rail-empty">Orca 插件未启用</div>';
      return;
    }
    if (!filtered.length) {
      listEl.innerHTML = '<div class="rail-empty">暂无符合条件的会话</div>';
      return;
    }
    var parts = [];
    for (i = 0; i < filtered.length; i++) {
      var item = filtered[i];
      var isUpdated = !!State.updatedConvMap[item.id] && item.id !== State.activeConvId;
      var dotCls = "dot" + (item.state === "waiting" ? " waiting" : (item.state === "working" ? " working" : ""));
      var actCls = (item.id === State.activeConvId ? " active" : "") + (isUpdated ? " updated" : "");
      var eff = item.effort_label ? (" · " + escHtml(item.effort_label)) : "";
      var ctxHtml = "";
      if (item.context_percent !== null && item.context_percent !== undefined) {
        var pctNum = Math.round(Number(item.context_percent));
        if (!isNaN(pctNum)) {
          ctxHtml = '<span class="ctx-chip' + (pctNum >= 65 ? " warn" : "") + '">' + pctNum + '%</span>';
        }
      }
      var rightMeta = "";
      if (isUpdated) {
        rightMeta = '<span class="conv-status-pill new">新消息</span>';
      } else if (item.state === "working") {
        rightMeta = '<span class="conv-status-pill run">运行中</span>';
      } else if (item.state === "waiting") {
        rightMeta = '<span class="conv-status-pill wait">待回复</span>';
      }
      var branchRaw = trim(item.branch || "");
      var branchLower = branchRaw.toLowerCase();
      var branchHtml = (branchRaw && branchLower !== "main" && branchLower !== "master")
        ? ('<span class="conv-branch">' + escHtml(branchRaw) + '</span>')
        : "";
      parts.push(
        '<button type="button" class="conv-item' + actCls + '" data-sid="' + escHtml(item.id) + '">' +
          '<div class="conv-top">' +
            '<div class="conv-ws-wrap">' +
              '<span class="' + dotCls + '"></span>' +
              '<span class="conv-ws">' + escHtml(item.workspace || item.agent || "会话") + '</span>' +
              branchHtml +
            '</div>' +
            '<span class="conv-time">' + escHtml(item.time_label || "") + '</span>' +
          '</div>' +
          '<div class="conv-title">' + escHtml(item.title || item.id) + '</div>' +
          '<div class="conv-meta">' +
            '<span class="conv-meta-l">' + escHtml(item.agent || "Agent") + eff + ctxHtml + '</span>' +
            rightMeta +
          '</div>' +
        '</button>'
      );
    }
    listEl.innerHTML = parts.join("");

    var nodes = listEl.querySelectorAll("[data-sid]");
    for (i = 0; i < nodes.length; i++) {
      nodes[i].onclick = function () {
        selectConv(this.getAttribute("data-sid"));
      };
    }
  }

  function renderMessages() {
    var stream = byId("msgStream");
    if (!State.messages.length) {
      stream.innerHTML = '<div class="empty-note">该会话暂无纯文本对话记录</div>';
      renderStreamFoot();
      return;
    }
    var aiName = (State.activeMeta && State.activeMeta.agent) ? State.activeMeta.agent : "Agent";
    var parts = [];
    var i;
    for (i = 0; i < State.messages.length; i++) {
      var m = State.messages[i];
      var isUser = (m.role === "user");
      var who = isUser ? "你" : aiName;
      var timeTxt = m.time_label ? ('<span>' + escHtml(m.time_label) + '</span>') : '<span></span>';
      parts.push(
        '<div class="msg ' + (isUser ? "user" : "ai") + '">' +
          '<div class="msg-meta">' +
            '<span class="msg-who">' + escHtml(who) + '</span>' +
            timeTxt +
          '</div>' +
          '<div class="msg-body">' + (m.html || "") + '</div>' +
        '</div>'
      );
    }
    stream.innerHTML = parts.join("");
    renderStreamFoot();
  }

  function stopPostPoll() {
    State.postPollGen += 1;
    if (State.postPollTimer) {
      clearTimeout(State.postPollTimer);
      State.postPollTimer = null;
    }
  }

  function stopAutoSync() {
    if (State.autoSyncTimer) {
      clearTimeout(State.autoSyncTimer);
      State.autoSyncTimer = null;
    }
  }

  function updateBotBtn() {
    var reader = byId("readerScroll");
    if (!reader) return;
    var atBottom = isNearBottom(reader, 90);
    var shouldShow = !atBottom;
    var changed = (shouldShow !== State.showBotBtn);
    State.showBotBtn = shouldShow;
    if (atBottom && State.hasUnreadInCurrent) {
      State.hasUnreadInCurrent = false;
      changed = true;
    }
    if (changed) renderBotControls();
  }

  function scrollToTop() {
    byId("readerScroll").scrollTop = 0;
    updateBotBtn();
  }

  function scrollToBottom() {
    var reader = byId("readerScroll");
    State.hasUnreadInCurrent = false;
    reader.scrollTop = reader.scrollHeight;
    State.showBotBtn = false;
    renderBotControls();
  }

  function scrollToLastAiStart() {
    var reader = byId("readerScroll");
    var stream = byId("msgStream");
    var aiNodes = stream.querySelectorAll(".msg.ai");
    var targetEl = aiNodes.length ? aiNodes[aiNodes.length - 1] : null;
    if (!targetEl) {
      var allNodes = stream.querySelectorAll(".msg");
      targetEl = allNodes.length ? allNodes[allNodes.length - 1] : null;
    }
    if (!targetEl) {
      scrollToTop();
      return;
    }
    var offset = State.topCollapsed ? 28 : 10;
    var topPos = targetEl.getBoundingClientRect().top - reader.getBoundingClientRect().top + reader.scrollTop - offset;
    reader.scrollTop = topPos < 0 ? 0 : topPos;
    updateBotBtn();
  }

  function smartScrollAfterLoad() {
    var reader = byId("readerScroll");
    var allNodes = byId("msgStream").querySelectorAll(".msg");
    if (!allNodes.length) {
      scrollToBottom();
      return;
    }
    var lastEl = allNodes[allNodes.length - 1];
    var isAi = (" " + lastEl.className + " ").indexOf(" ai ") !== -1;
    if (isAi && lastEl.offsetHeight > Math.floor((reader.clientHeight || 400) * 0.75)) {
      scrollToLastAiStart();
    } else {
      scrollToBottom();
    }
  }

  function currentSuggestion() {
    if (State.suggestSessionId !== State.activeConvId) return "";
    if (!State.suggestions || !State.suggestions.length) return "";
    var idx = State.suggIdx;
    if (idx < 0 || idx >= State.suggestions.length) idx = 0;
    return State.suggestions[idx] || "";
  }

  function clearSuggestPoll() {
    if (State.suggestPollTimer) {
      clearTimeout(State.suggestPollTimer);
      State.suggestPollTimer = null;
    }
  }

  function applySuggestState(sid, st) {
    if (!st || !st.available) return;
    if (st.activeSessionId && st.activeSessionId !== sid) return;
    State.suggestCtxPct = (st.contextPercent !== undefined && st.contextPercent !== null)
      ? st.contextPercent
      : null;
    State.suggestCtxAction = st.contextAction || null;
    State.suggestSessionId = sid;
    var clean = [];
    var raw = st.suggestions || [];
    var i;
    for (i = 0; i < raw.length && clean.length < 3; i++) {
      var s = trim(raw[i]);
      if (s) clean.push(s);
    }
    State.suggestions = clean;
    State.suggIdx = 0;
    renderInfoBar();
    syncReplyControls();
  }

  function fetchSuggestAfterReply(sid, attempt) {
    clearSuggestPoll();
    if (!ORCA_ENABLED || sid !== State.activeConvId) return;
    State.suggestPollTimer = setTimeout(function () {
      State.suggestPollTimer = null;
      if (sid !== State.activeConvId) return;
      xhrJson("GET", "/api/desk/suggest/state", null, 8000, function (err, status, data) {
        if (sid !== State.activeConvId) return;
        if (!err && data && data.available) {
          applySuggestState(sid, data);
          if (data.status === "loading" && attempt < 1) {
            fetchSuggestAfterReply(sid, attempt + 1);
          }
        }
      });
    }, attempt === 0 ? 2500 : 6000);
  }

  function syncSuggestContext(sid) {
    State.suggestSyncGen += 1;
    var myGen = State.suggestSyncGen;
    xhrJson("POST", "/api/desk/suggest/select", { orcaSessionId: sid }, 8000, function (err, status, data) {
      if (myGen !== State.suggestSyncGen || sid !== State.activeConvId) return;
      if (!err && data && data.state && data.state.available) {
        applySuggestState(sid, data.state);
      }
    });
  }

  function processActivitySignal(data) {
    var gTs = Number(data.global_activity_at || 0);
    if (gTs > 0) {
      if (State.listSeenTs <= 0) {
        State.listSeenTs = gTs;
        State.lastConvsRefreshTs = gTs;
      }
      if (gTs > State.globalActivityAt) {
        State.globalActivityAt = gTs;
      }
    }
    var cnt = Number(data.other_updated_count || 0);
    var ids = data.other_updated_ids || [];
    var i;
    if (cnt > 0) {
      for (i = 0; i < ids.length; i++) {
        if (ids[i] && ids[i] !== State.activeConvId) {
          State.updatedConvMap[ids[i]] = true;
        }
      }
      State.otherUpdatedCount = cnt;
      if (State.railOpen && gTs > State.lastConvsRefreshTs) {
        State.lastConvsRefreshTs = gTs;
        State.listSeenTs = Math.max(State.listSeenTs, gTs);
        State.otherUpdatedCount = 0;
        loadConvs(true);
      } else {
        renderRail();
      }
    }
    renderLeftBadge();
  }

  function scheduleAutoSync(delayMs) {
    stopAutoSync();
    if (!ORCA_ENABLED || !State.activeConvId || State.postPollTimer) return;
    State.autoSyncTimer = setTimeout(function () {
      State.autoSyncTimer = null;
      if (!ORCA_ENABLED || !State.activeConvId || State.postPollTimer) return;
      if (isPageHidden() || State.mkOpen || State.mvOpen || State.drOpen || State.hpOpen || State.micPhase === "recording" || State.micPhase === "processing" || State.autoSyncInFlight) {
        scheduleAutoSync(AUTO_SYNC_IDLE_MS);
        return;
      }
      fetchConversation(State.activeConvId, "auto", null);
    }, delayMs || AUTO_SYNC_IDLE_MS);
  }

  function schedulePostPoll(sid, baselineKey, isWorkingWatch) {
    stopPostPoll();
    stopAutoSync();
    State.postWatchMuted = false;
    State.postBaselineKey = baselineKey || "";
    State.postSawWorking = !!isWorkingWatch;
    State.postPollStartMs = new Date().getTime();
    State.isWorkingNow = !!isWorkingWatch;
    renderStreamFoot();
    function onStopClick() {
      stopPostPoll();
      State.postWatchMuted = true;
      setStrip("idle", "");
      scheduleAutoSync(AUTO_SYNC_IDLE_MS);
    }
    var msg = isWorkingWatch
      ? "AI 正在运行，低频自动追更中（完成后自动停止）…"
      : "已发送，低频等待回复中（完成后自动停止）…";
    setStrip("waiting", msg, isWorkingWatch ? "停止追更" : "停止等待", onStopClick);
    function tick() {
      if (sid !== State.activeConvId) {
        stopPostPoll();
        return;
      }
      if (!State.postSawWorking && (new Date().getTime() - State.postPollStartMs) > POST_IDLE_WAIT_MS) {
        stopPostPoll();
        setStrip("idle", "");
        scheduleAutoSync(AUTO_SYNC_IDLE_MS);
        return;
      }
      fetchConversation(sid, "post", function (gotNewAssistant, isWorking, nearBottom, failed) {
        if (failed) {
          State.postPollTimer = setTimeout(tick, AUTO_SYNC_ERR_MS);
          return;
        }
        if (isWorking) {
          if (!State.postSawWorking) {
            State.postSawWorking = true;
            setStrip("waiting", "AI 正在运行，低频自动追更中（完成后自动停止）…", "停止追更", onStopClick);
          }
          if (sid === State.activeConvId) {
            State.postPollTimer = setTimeout(tick, POST_SEND_POLL_MS);
          }
          return;
        }
        if (gotNewAssistant || State.postSawWorking) {
          stopPostPoll();
          setStrip("idle", "");
          if (!isWorkingWatch || nearBottom) {
            smartScrollAfterLoad();
          } else {
            State.hasUnreadInCurrent = true;
            renderBotControls();
          }
          showInlineStatus("已收到回复", false);
          fetchSuggestAfterReply(sid, 0);
          scheduleAutoSync(AUTO_SYNC_IDLE_MS);
        } else if (sid === State.activeConvId) {
          State.postPollTimer = setTimeout(tick, POST_SEND_POLL_MS);
        }
      });
    }
    State.postPollTimer = setTimeout(tick, isWorkingWatch ? POST_SEND_POLL_MS : 900);
  }

  function applyConvMeta(sid, data, conv) {
    State.activeMeta = metaFromConv(sid, data, conv);
    if (data.context_percent !== undefined && data.context_percent !== null) {
      var prevRounded = (conv && conv.context_percent !== null && conv.context_percent !== undefined)
        ? Math.round(Number(conv.context_percent))
        : null;
      var nextRounded = Math.round(Number(data.context_percent));
      State.sqliteCtxPct = data.context_percent;
      if (conv) {
        conv.context_percent = data.context_percent;
        if (prevRounded !== nextRounded) renderRail();
      }
    }
    State.totalMessages = data.total_messages || 0;
  }

  /* Unified conversation loader: mode = "initial" | "earlier" | "post" | "auto" */
  function fetchConversation(sid, mode, doneCb) {
    if (!ORCA_ENABLED || !sid) return;
    var isEarlier = (mode === "earlier");
    var isPost = (mode === "post");
    var postGen = State.postPollGen;
    var myEnvGen = State.envGen;
    var myEnv = State.activeEnv;
    var settled = false;
    var isAuto = (mode === "auto");
    var isInitial = (mode === "initial");
    var reqLimit = (isAuto && State.loadedEarlier) ? Math.min(200, State.messages.length + 10) : 100;
    var url = "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "?limit=" + reqLimit + envQueryPart();
    if (isEarlier && State.nextBefore) {
      url += "&before=" + encodeURIComponent(State.nextBefore);
    } else if ((isPost || isAuto) && State.syncKey) {
      url += "&if_key=" + encodeURIComponent(State.syncKey);
    }
    if (!isEarlier && myEnv === "local" && State.listSeenTs > 0) {
      url += "&list_ts=" + encodeURIComponent(String(State.listSeenTs));
    }

    var earlierBtn = byId("earlierBtn");
    if (isEarlier && earlierBtn) earlierBtn.disabled = true;
    if (isAuto) State.autoSyncInFlight = true;

    xhrJson("GET", url, null, isAuto ? 10000 : 12000, function (err, status, data) {
      // Network failures can trigger both readyState 4 and an error event.
      if (settled || (isPost && postGen !== State.postPollGen)) return;
      settled = true;
      if (isEarlier && earlierBtn) earlierBtn.disabled = false;
      if (isAuto) State.autoSyncInFlight = false;
      if (myEnvGen !== State.envGen || myEnv !== State.activeEnv || sid !== State.activeConvId) return;

      if (err || !data || !data.ok) {
        State.syncErr = true;
        renderStreamFoot();
        if (isInitial) {
          byId("msgStream").innerHTML = '<div class="empty-note">读取失败：' + escHtml(err || (data && data.error) || "离线") + '</div>';
          showInlineStatus("读取失败", true);
        } else if (isEarlier) {
          showInlineStatus("加载更早消息失败，请重试", true);
        }
        if (isAuto) {
          scheduleAutoSync(AUTO_SYNC_ERR_MS);
        } else if (doneCb) {
          doneCb(false, false, false, true);
        }
        return;
      }

      State.syncErr = false;
      State.lastSyncTimeLabel = nowHHMM();
      if (data.sync_key !== undefined && data.sync_key !== null && !isEarlier) {
        State.syncKey = data.sync_key;
      }
      var workingNow = !!data.is_working;
      State.isWorkingNow = workingNow;
      if (!workingNow) State.postWatchMuted = false;

      if (!isEarlier) {
        processActivitySignal(data);
      }

      var reader = byId("readerScroll");
      var nearBottom = isNearBottom(reader, 90);

      if (data.unchanged) {
        renderStreamFoot();
        if (isPost && doneCb) {
          doneCb(false, workingNow, nearBottom);
        } else if (workingNow && !State.postPollTimer && !State.postWatchMuted) {
          schedulePostPoll(sid, State.latestKey, true);
        } else if (!State.postPollTimer) {
          scheduleAutoSync(AUTO_SYNC_IDLE_MS);
        }
        return;
      }

      var conv = findConv(sid);
      applyConvMeta(sid, data, conv);
      var incoming = data.messages || [];
      var prevLatestKey = State.latestKey;
      var newLatestKey = data.latest_key || "";

      if (isEarlier) {
        var oldScrollH = reader.scrollHeight;
        var oldScrollT = reader.scrollTop;
        State.loadedEarlier = true;
        State.messages = incoming.concat(State.messages);
        State.hasMore = !!data.has_more;
        State.nextBefore = data.next_before || "";
        renderInfoBar();
        renderMessages();
        reader.scrollTop = oldScrollT + (reader.scrollHeight - oldScrollH);
        updateBotBtn();
        showInlineStatus("已加载 " + incoming.length + " 条", false);
        return;
      }

      if (isAuto && State.loadedEarlier && !nearBottom && incoming.length < State.messages.length) {
        State.hasUnreadInCurrent = true;
        renderInfoBar();
        renderBotControls();
        renderStreamFoot();
        showInlineStatus("有新内容，点 ↻ 同步", false);
      } else {
        var changed = (newLatestKey !== prevLatestKey) || (incoming.length !== State.messages.length);
        State.messages = incoming;
        State.hasMore = !!data.has_more;
        State.nextBefore = data.next_before || "";
        State.latestKey = newLatestKey;
        renderInfoBar();
        if (isInitial || changed) {
          renderMessages();
          if (isInitial || nearBottom) {
            State.hasUnreadInCurrent = false;
            smartScrollAfterLoad();
          } else {
            State.hasUnreadInCurrent = true;
            renderBotControls();
            if (isAuto) showInlineStatus("有新回复", false);
          }
        } else {
          renderStreamFoot();
        }
      }

      var lastMsg = incoming.length ? incoming[incoming.length - 1] : null;
      var gotNewAssistant = !!(lastMsg && lastMsg.role === "assistant" && newLatestKey && newLatestKey !== prevLatestKey);
      if (isPost && doneCb) {
        var gotReply = !!(lastMsg && lastMsg.role === "assistant" && newLatestKey && newLatestKey !== State.postBaselineKey);
        doneCb(gotReply, workingNow, nearBottom);
        return;
      }
      if (!State.postPollTimer && !State.postWatchMuted && (workingNow || (isInitial && conv && conv.state === "working"))) {
        schedulePostPoll(sid, State.latestKey, true);
      } else if (!State.postPollTimer) {
        if (isAuto && gotNewAssistant && !isRemoteEnv()) fetchSuggestAfterReply(sid, 0);
        scheduleAutoSync(AUTO_SYNC_IDLE_MS);
      }
    });
  }

  function selectConv(sid) {
    if (!sid) return;
    stopPostPoll();
    stopAutoSync();
    clearSuggestPoll();
    resetAllActionArms();
    State.activeConvId = sid;
    State.initialDetailSent = true;
    State.sqliteCtxPct = null;
    State.suggestCtxPct = null;
    State.suggestCtxAction = null;
    State.suggestSessionId = "";
    State.suggestions = [];
    State.suggIdx = 0;
    State.nextBefore = "";
    State.hasMore = false;
    State.latestKey = "";
    State.syncKey = "";
    State.loadedEarlier = false;
    State.postWatchMuted = false;
    State.hasUnreadInCurrent = false;
    State.isWorkingNow = false;
    State.syncErr = false;
    State.messages = [];
    if (State.updatedConvMap[sid]) {
      delete State.updatedConvMap[sid];
    }
    State.activeMeta = metaFromConv(sid, null, findConv(sid));
    if (!isRemoteEnv()) {
      State.localConvId = sid;
      savePrefs();
    }
    renderRail();
    renderInfoBar();
    renderBotControls();
    renderStreamFoot();
    byId("msgStream").innerHTML = '<div class="empty-note">正在读取对话…</div>';
    if (isNarrow()) setRailOpen(false);
    fetchConversation(sid, "initial", null);
    if (!isRemoteEnv()) syncSuggestContext(sid);
  }

  function loadConvs(force, preserveActive, switchToSid, retryLeft, doneCb) {
    if (!ORCA_ENABLED) {
      renderRail();
      renderInfoBar();
      byId("msgStream").innerHTML = '<div class="empty-note">请先在 /settings 启用 Orca 远程插件</div>';
      if (doneCb) doneCb(false, "未启用 Orca");
      return;
    }
    var myEnvGen = State.envGen;
    var myEnv = State.activeEnv;
    var url = "/api/desk/orca/conversations?limit=15" + envQueryPart() + (force ? "&refresh=1" : "");
    xhrJson("GET", url, null, 10000, function (err, status, data) {
      if (myEnvGen !== State.envGen || myEnv !== State.activeEnv) return;
      if (err || !data || !data.ok) {
        if (!State.convs.length || !preserveActive) {
          byId("convList").innerHTML = '<div class="rail-empty">读取失败：' + escHtml(err || (data && data.error) || "离线") + '</div>';
          if (!State.activeConvId) {
            byId("msgStream").innerHTML = '<div class="empty-note">读取失败（' + escHtml(State.activeEnvLabel || myEnv) + '）：' + escHtml(err || (data && data.error) || "离线") + '</div>';
          }
        }
        if (doneCb) doneCb(false, err || "离线");
        return;
      }
      var incoming = data.conversations || [];
      if (!switchToSid && preserveActive && State.activeConvId) {
        var found = false;
        var k;
        for (k = 0; k < incoming.length; k++) {
          if (incoming[k].id === State.activeConvId) { found = true; break; }
        }
        if (!found) {
          var prev = findConv(State.activeConvId);
          if (prev) incoming = [prev].concat(incoming);
        }
      }
      State.convs = incoming;
      renderRail();
      if (switchToSid) {
        if (findConv(switchToSid)) {
          selectConv(switchToSid);
        } else if (retryLeft && retryLeft > 0) {
          setTimeout(function () {
            loadConvs(true, false, switchToSid, retryLeft - 1);
          }, 1000);
        }
        if (doneCb) doneCb(true, "");
        return;
      }
      if (!State.convs.length) {
        State.activeConvId = "";
        State.activeMeta = null;
        renderInfoBar();
        byId("msgStream").innerHTML = '<div class="empty-note">暂无 Orca 会话</div>';
        if (doneCb) doneCb(true, "");
        return;
      }
      var cur = State.activeConvId ? findConv(State.activeConvId) : null;
      if (!cur) {
        if (!preserveActive) selectConv(State.convs[0].id);
      } else if (!State.initialDetailSent) {
        selectConv(State.activeConvId);
      } else if (!State.activeMeta || (!State.activeMeta.workspace && cur.workspace)) {
        State.activeMeta = metaFromConv(State.activeConvId, State.activeMeta, cur);
        renderInfoBar();
      }
      if (doneCb) doneCb(true, "");
    });
  }

  function switchToLaunchedConv(targetSid) {
    if (findConv(targetSid)) {
      selectConv(targetSid);
      setTimeout(function () { loadConvs(true, true); }, 1500);
    } else {
      loadConvs(true, false, targetSid, 2);
    }
  }

  function handleCompact() {
    if (isRemoteEnv() || !State.activeConvId || State.compactBusy) return;
    if (!State.compactArmed) {
      resetAllActionArms();
      State.compactArmed = true;
      renderActionButtons();
      if (State.compactArmTimer) clearTimeout(State.compactArmTimer);
      State.compactArmTimer = setTimeout(resetCompactArm, 4000);
      return;
    }
    var sid = State.activeConvId;
    resetCompactArm();
    State.compactBusy = true;
    renderActionButtons();
    setStrip("busy", "正在发送压缩指令…", "");
    xhrJson("POST", "/api/desk/orca/conversations/" + encodeURIComponent(sid) + "/compact", {}, 15000, function (err, status, data) {
      State.compactBusy = false;
      renderActionButtons();
      if (err || (data && data.ok === false)) {
        setStrip("error", "压缩失败：" + (err || (data && data.error) || ""), "关闭", function () { setStrip("idle", ""); });
        return;
      }
      setStrip("idle", "");
      showInlineStatus("已发起压缩", false);
      setTimeout(function () {
        if (sid === State.activeConvId) {
          fetchConversation(sid, "initial", null);
          syncSuggestContext(sid);
        }
      }, 900);
    });
  }

  function handleClear() {
    if (isRemoteEnv() || !State.activeConvId || State.clearBusy) return;
    if (!State.clearArmed) {
      resetAllActionArms();
      State.clearArmed = true;
      renderActionButtons();
      if (State.clearArmTimer) clearTimeout(State.clearArmTimer);
      State.clearArmTimer = setTimeout(resetClearArm, 4000);
      return;
    }
    var sid = State.activeConvId;
    resetClearArm();
    State.clearBusy = true;
    renderActionButtons();
    setStrip("busy", "正在清空当前会话上下文…", "");
    xhrJson("POST", "/api/desk/orca/conversations/" + encodeURIComponent(sid) + "/clear", {}, 15000, function (err, status, data) {
      State.clearBusy = false;
      renderActionButtons();
      if (err || (data && data.ok === false)) {
        setStrip("error", "清空失败：" + (err || (data && data.error) || ""), "关闭", function () { setStrip("idle", ""); });
        return;
      }
      setStrip("idle", "");
      showInlineStatus("已清空上下文", false);
      State.sqliteCtxPct = null;
      State.suggestCtxPct = null;
      State.syncKey = "";
      renderInfoBar();
      setTimeout(function () {
        if (sid === State.activeConvId) {
          fetchConversation(sid, "initial", null);
          syncSuggestContext(sid);
          loadConvs(true, true);
        }
      }, 900);
    });
  }

  function handleTidy() {
    if (isRemoteEnv() || !State.activeConvId || State.tidyBusy || State.drBusy) return;
    if (!State.tidyArmed) {
      resetAllActionArms();
      State.tidyArmed = true;
      renderActionButtons();
      setStrip("busy", "再次点击右侧「TD」触发 tidy 轻重整当前未提交改动（4 秒自动取消）", "取消", function () {
        resetTidyArm(true);
      });
      if (State.tidyArmTimer) clearTimeout(State.tidyArmTimer);
      State.tidyArmTimer = setTimeout(function () {
        resetTidyArm(true);
      }, 4000);
      return;
    }
    var sid = State.activeConvId;
    var baseKey = State.latestKey;
    resetTidyArm(false);
    State.tidyBusy = true;
    renderActionButtons();
    setStrip("busy", "正在触发 tidy 轻重整…", "");
    xhrJson("POST", "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "/tidy", {}, 15000, function (err, status, data) {
      State.tidyBusy = false;
      renderActionButtons();
      if (err || (data && data.ok === false)) {
        setStrip("error", "触发 tidy 失败：" + (err || (data && data.error) || ""), "关闭", function () { setStrip("idle", ""); });
        return;
      }
      showInlineStatus("已触发 tidy", false);
      schedulePostPoll(sid, baseKey, false);
    });
  }

  function setDrErr(msg) {
    var el = byId("drErrMsg");
    if (!el) return;
    if (msg) {
      el.textContent = msg;
      el.className = "dr-err show";
    } else {
      el.textContent = "";
      el.className = "dr-err";
    }
  }

  function bindDrButtons(groupId, attr, stateKey) {
    var wrap = byId(groupId);
    var selector = "[" + attr + "]";
    function sync() {
      var buttons = wrap.querySelectorAll(selector);
      for (var k = 0; k < buttons.length; k++) {
        var value = buttons[k].getAttribute(attr) || "";
        buttons[k].className = "eng-btn" + (value === State[stateKey] ? " on" : "");
      }
    }
    function select() {
      State[stateKey] = this.getAttribute(attr) || "";
      sync();
    }
    var buttons = wrap.querySelectorAll(selector);
    for (var k = 0; k < buttons.length; k++) buttons[k].onclick = select;
    return sync;
  }

  function openDeepReviewModal() {
    if (isRemoteEnv() || !State.activeConvId || State.drBusy) return;
    resetAllActionArms();
    State.drOpen = true;
    State.drAgent = "";
    State.drEffort = "";
    var meta = State.activeMeta;
    var curConv = findConv(State.activeConvId);
    var wsName = (meta && meta.workspace) || (curConv && curConv.workspace) || "当前工作区";
    var curBranch = (curConv && curConv.branch) ? trim(curConv.branch) : "";
    var curBranchLower = curBranch.toLowerCase();
    var wsLabel = (curBranch && curBranchLower !== "main" && curBranchLower !== "master")
      ? (wsName + " (" + curBranch + ")")
      : wsName;
    var curAgent = (meta && meta.agent) || (curConv && curConv.agent) || "当前";
    byId("drWorkspaceTag").textContent = "目标工作区：" + wsLabel;
    byId("drSameAgentBtn").textContent = "同当前 (" + curAgent + ")";
    byId("drScopeInput").value = "";
    setDrErr("");
    syncDrEngineBtns();
    syncDrEffortBtns();
    byId("drOverlay").className = "dr-overlay show";
  }

  function closeDeepReviewModal() {
    if (State.drBusy) return;
    State.drOpen = false;
    byId("drOverlay").className = "dr-overlay";
    setDrErr("");
  }

  function launchDeepReview() {
    if (!State.activeConvId || State.drBusy) return;
    var sid = State.activeConvId;
    var scope = trim(byId("drScopeInput").value);
    var chosen = State.drAgent || "";
    State.drBusy = true;
    renderActionButtons();
    byId("drGoBtn").disabled = true;
    byId("drGoBtn").textContent = "启动中…";
    byId("drCancelBtn").disabled = true;
    byId("drCloseBtn").disabled = true;
    setDrErr("");
    xhrJson("POST", "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "/deep-review", {
      agent: chosen,
      scope: scope,
      effort: State.drEffort || ""
    }, 25000, function (err, status, data) {
      State.drBusy = false;
      byId("drGoBtn").disabled = false;
      byId("drGoBtn").textContent = "启动新审查会话";
      byId("drCancelBtn").disabled = false;
      byId("drCloseBtn").disabled = false;
      renderActionButtons();
      if (err || !data || !data.ok) {
        setDrErr("启动失败：" + (err || (data && data.error) || "未知错误"));
        return;
      }
      State.drOpen = false;
      byId("drOverlay").className = "dr-overlay";
      if (data.new_session_id) {
        showInlineStatus("已启动审查会话", false);
        switchToLaunchedConv(data.new_session_id);
      } else {
        loadConvs(true, true);
        showInlineStatus("已发起深度审查，请查看左侧列表", false);
      }
    });
  }

  function setHpErr(msg) {
    var el = byId("hpErrMsg");
    if (!el) return;
    if (msg) {
      el.textContent = msg;
      el.className = "dr-err show";
    } else {
      el.textContent = "";
      el.className = "dr-err";
    }
  }

  function syncHpControls() {
    var inp = byId("hpInput");
    var goBtn = byId("hpGoBtn");
    var autoBtn = byId("hpAutoSwitchBtn");
    if (goBtn) {
      goBtn.disabled = State.hpBusy || !trim(inp ? inp.value : "");
      goBtn.textContent = State.hpBusy ? "派发中…" : "派发到轻量会话";
    }
    if (autoBtn) {
      autoBtn.className = State.hpAutoSwitch ? "hp-chk-btn" : "hp-chk-btn off";
      autoBtn.textContent = State.hpAutoSwitch ? "✓ 自动切到轻量会话" : "留在当前主对话";
    }
  }

  function renderHpPrompts() {
    var wrap = byId("hpPrompts");
    if (!wrap) return;
    var list = State.hpPrompts || [];
    var parts = [];
    var k;
    for (k = 0; k < list.length; k++) {
      parts.push(
        '<button type="button" class="hp-pill' + (k === State.hpPickedIdx ? " on" : "") + '" data-hp-idx="' + k + '">' +
          escHtml(list[k]) +
        '</button>'
      );
    }
    wrap.innerHTML = parts.join("");
    var btns = wrap.querySelectorAll("[data-hp-idx]");
    for (k = 0; k < btns.length; k++) {
      btns[k].onclick = function () {
        var idx = Number(this.getAttribute("data-hp-idx"));
        if (isNaN(idx) || idx < 0 || idx >= State.hpPrompts.length) return;
        State.hpPickedIdx = idx;
        byId("hpInput").value = State.hpPrompts[idx];
        setHpErr("");
        renderHpPrompts();
        syncHpControls();
      };
    }
  }

  function openHelperModal() {
    if (isRemoteEnv() || !State.activeConvId || State.hpBusy || State.drBusy) return;
    var sid = State.activeConvId;
    resetAllActionArms();
    State.hpOpen = true;
    State.hpLoadGen += 1;
    var myGen = State.hpLoadGen;
    var meta = State.activeMeta;
    var curConv = findConv(sid);
    var wsName = (meta && meta.workspace) || (curConv && curConv.workspace) || "当前工作区";
    byId("hpWorkspaceTag").textContent = "工作区：" + wsName;
    byId("hpModelTag").textContent = "模型：同步中…";
    var routeEl = byId("hpRouteTag");
    if (routeEl) routeEl.style.display = "none";
    State.hpPrompts = ["检查改动并 commit", "推送当前分支 (push)"];
    State.hpPickedIdx = -1;
    byId("hpInput").value = "";
    setHpErr("");
    renderHpPrompts();
    syncHpControls();
    byId("hpOverlay").className = "dr-overlay show";

    xhrJson("GET", "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "/helper", null, 10000, function (err, status, data) {
      if (myGen !== State.hpLoadGen || !State.hpOpen || sid !== State.activeConvId) return;
      if (err || !data || !data.ok) {
        byId("hpModelTag").textContent = "模型：默认轻量引擎";
        setHpErr("同步 orca-suggest 配置失败，仍可直接输入发送");
        return;
      }
      if (data.workspace) {
        byId("hpWorkspaceTag").textContent = "工作区：" + data.workspace;
      }
      byId("hpModelTag").textContent = "模型：" + (data.model_label || "默认轻量引擎");
      if (routeEl && data.route_label) {
        routeEl.textContent = "通道：" + data.route_label;
        var isIso = (data.route_mode === "isolated_launch");
        routeEl.className = "hp-chip " + (isIso ? "route-iso" : "route-sync");
        routeEl.style.display = "inline-block";
      }
      if (data.quick_prompts && data.quick_prompts.length) {
        State.hpPrompts = data.quick_prompts;
        if (!trim(byId("hpInput").value)) {
          State.hpPickedIdx = 0;
          byId("hpInput").value = data.quick_prompts[0];
        }
        renderHpPrompts();
        syncHpControls();
      }
    });
  }

  function closeHelperModal() {
    if (State.hpBusy) return;
    State.hpOpen = false;
    State.hpLoadGen += 1;
    byId("hpOverlay").className = "dr-overlay";
    setHpErr("");
  }

  function dispatchHelper() {
    if (!State.activeConvId || State.hpBusy) return;
    var text = trim(byId("hpInput").value);
    if (!text) return;
    var sid = State.activeConvId;
    var baseKey = State.latestKey;
    State.hpBusy = true;
    renderActionButtons();
    byId("hpCancelBtn").disabled = true;
    byId("hpCloseBtn").disabled = true;
    setHpErr("");
    syncHpControls();

    xhrJson("POST", "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "/helper", {
      text: text
    }, 30000, function (err, status, data) {
      State.hpBusy = false;
      byId("hpCancelBtn").disabled = false;
      byId("hpCloseBtn").disabled = false;
      renderActionButtons();
      syncHpControls();
      if (err || !data || !data.ok) {
        setHpErr("派发失败：" + (err || (data && data.error) || "未知错误"));
        return;
      }
      State.hpOpen = false;
      State.hpLoadGen += 1;
      byId("hpOverlay").className = "dr-overlay";
      var msg = data.message || "已派发到轻量会话";
      if (State.hpAutoSwitch && data.session_id) {
        if (data.session_id !== sid) {
          showInlineStatus(msg, false);
          switchToLaunchedConv(data.session_id);
        } else {
          showInlineStatus(msg, false);
          schedulePostPoll(sid, baseKey, false);
        }
      } else {
        showInlineStatus(msg, false);
        setTimeout(function () { loadConvs(true, true); }, 1500);
      }
    });
  }

  function syncReplyControls() {
    var input = byId("replyInput");
    var sendBtn = byId("sendBtn");
    var cycleBtn = byId("suggCycleBtn");
    var val = trim(input.value);
    var busy = (State.micPhase === "recording" || State.micPhase === "processing");
    var curSugg = currentSuggestion();
    var remoteEnv = !!(State.activeEnv && State.activeEnv !== "local");
    var hasDefaultSugg = (!val && !busy && !!State.activeConvId && !!curSugg);
    input.placeholder = curSugg
      ? curSugg
      : (remoteEnv ? ("回复远端会话（" + (State.activeEnvLabel || State.activeEnv) + "）…") : DEFAULT_PLACEHOLDER);
    sendBtn.disabled = ((!val && !hasDefaultSugg) || busy || !State.activeConvId);
    sendBtn.textContent = hasDefaultSugg ? "发预测" : "发送";
    if (cycleBtn) {
      if (!val && !busy && State.suggestSessionId === State.activeConvId && State.suggestions.length > 1) {
        cycleBtn.textContent = (State.suggIdx + 1) + "/" + State.suggestions.length;
        cycleBtn.style.display = "inline-block";
      } else {
        cycleBtn.style.display = "none";
      }
    }
    input.className = "reply-input" + (State.micPhase === "review" && val ? " ready" : "");
    var micBtn = byId("micBtn");
    if (State.micPhase === "recording") {
      micBtn.className = "act-btn recording";
      micBtn.disabled = false;
      micBtn.textContent = "停止 " + (State.micSec < 10 ? "0" : "") + State.micSec + "s";
    } else if (State.micPhase === "processing") {
      micBtn.className = "act-btn";
      micBtn.disabled = true;
      micBtn.textContent = "识别中…";
    } else {
      micBtn.className = "act-btn";
      micBtn.disabled = false;
      micBtn.textContent = (State.micPhase === "review") ? "续录" : "Mac 录音";
    }
  }

  function sendTextReply() {
    var input = byId("replyInput");
    var text = trim(input.value);
    var usedSugg = false;
    var curSugg = currentSuggestion();
    if (!text && curSugg) {
      text = curSugg;
      usedSugg = true;
    }
    if (!text || !State.activeConvId) return;
    if (State.micPhase === "recording" || State.micPhase === "processing") return;
    var sid = State.activeConvId;
    var baseKey = State.latestKey;
    clearSuggestPoll();
    State.suggestions = [];
    State.suggIdx = 0;
    byId("sendBtn").disabled = true;
    setStrip("busy", usedSugg ? "正在发送预测…" : "正在发送…", "");
    var sendPayload = { text: text };
    if (State.activeEnv && State.activeEnv !== "local") {
      sendPayload.env = State.activeEnv;
    }
    xhrJson("POST", "/api/desk/orca/conversations/" + encodeURIComponent(sid) + "/send", sendPayload, 15000, function (err, status, data) {
      if (err || (data && data.ok === false)) {
        setStrip("error", "发送失败：" + (err || (data && data.error) || ""), "关闭", function () { setStrip("idle", ""); });
        syncReplyControls();
        return;
      }
      input.value = "";
      State.micPhase = "idle";
      syncReplyControls();
      showInlineStatus(usedSugg ? "已发预测" : "已发送", false);
      schedulePostPoll(sid, baseKey, false);
    });
  }

  /* Mac remote mic (never uses iPad 2 mic; text fills input for review first) */
  function clearMicTimers() {
    if (State.micPollTimer) { clearTimeout(State.micPollTimer); State.micPollTimer = null; }
    if (State.micSecTimer) { clearInterval(State.micSecTimer); State.micSecTimer = null; }
  }

  function appendMicText(inputEl, text) {
    var prevVal = String(inputEl.value || "");
    var hadPrev = !!trim(prevVal);
    var restoreVal = hadPrev ? prevVal : "";
    var sep = (hadPrev && !/\s$/.test(prevVal)) ? " " : "";
    var added = hadPrev ? (sep + text) : text;
    var nextVal = hadPrev ? (prevVal + added) : text;
    inputEl.value = nextVal;
    return {
      restoreVal: restoreVal,
      nextVal: nextVal,
      added: added,
      appended: hadPrev
    };
  }

  function renderMicRecordingStrip() {
    var s = State.micSec < 10 ? ("0" + State.micSec) : String(State.micSec);
    setStrip("recording", "● Mac 话筒录音中 00:" + s + "（说完自动停，或点左下停止）", "取消", cancelMic);
  }

  function resetMicIdle() {
    State.micGen += 1;
    clearMicTimers();
    State.micJobId = "";
    State.micPhase = "idle";
    syncReplyControls();
    if (!State.postPollTimer) scheduleAutoSync(AUTO_SYNC_IDLE_MS);
  }

  function cancelMic() {
    var jid = State.micJobId;
    setStrip("idle", "");
    resetMicIdle();
    cancelMicJob(jid);
  }

  function cancelMicJob(jid) {
    if (jid) {
      xhrJson("POST", "/api/desk/voice/mac-mic/stop", { job_id: jid, cancel: true }, 8000, function () {});
    }
  }

  function pollMicJob(jobId) {
    if (!jobId || jobId !== State.micJobId) return;
    xhrJson("GET", "/api/desk/voice/mac-mic/jobs/" + encodeURIComponent(jobId), null, 8000, function (err, status, data) {
      if (jobId !== State.micJobId) return;
      if (err || !data || !data.job) {
        setStrip("error", "Mac 录音状态查询失败：" + (err || "未知错误"), "关闭", function () { setStrip("idle", ""); });
        resetMicIdle();
        return;
      }
      var job = data.job;
      if (job.state === "recording") {
        State.micPhase = "recording";
        renderMicRecordingStrip();
        syncReplyControls();
        State.micPollTimer = setTimeout(function () { pollMicJob(jobId); }, MIC_POLL_MS);
      } else if (job.state === "processing") {
        State.micPhase = "processing";
        if (State.micSecTimer) { clearInterval(State.micSecTimer); State.micSecTimer = null; }
        setStrip("busy", "Mac 正在识别语音…", "取消", cancelMic);
        syncReplyControls();
        State.micPollTimer = setTimeout(function () { pollMicJob(jobId); }, MIC_POLL_MS);
      } else if (job.state === "done") {
        clearMicTimers();
        State.micJobId = "";
        var text = trim(job.text || "");
        if (text) {
          var inputEl = byId("replyInput");
          var res = appendMicText(inputEl, text);
          State.micPhase = "review";
          setStrip(
            "review",
            res.appended
              ? "已追加识别文字，请核对或编辑后再点「发送」"
              : "已填入识别文字，请核对或编辑后再点「发送」",
            "撤销本段",
            function () {
              var el = byId("replyInput");
              var cur = String(el.value || "");
              if (cur === res.nextVal) {
                el.value = res.restoreVal;
              } else if (res.added && cur.length >= res.added.length && cur.slice(cur.length - res.added.length) === res.added) {
                el.value = cur.slice(0, cur.length - res.added.length);
              }
              State.micPhase = "idle";
              setStrip("idle", "");
              syncReplyControls();
            }
          );
        } else {
          State.micPhase = "idle";
          setStrip("error", "未识别到有效文字", "关闭", function () { setStrip("idle", ""); });
        }
        syncReplyControls();
        if (!State.postPollTimer) scheduleAutoSync(AUTO_SYNC_IDLE_MS);
      } else if (job.state === "cancelled") {
        setStrip("idle", "");
        resetMicIdle();
      } else {
        setStrip("error", "Mac 录音失败：" + (job.error || "未知错误"), "关闭", function () { setStrip("idle", ""); });
        resetMicIdle();
      }
    });
  }

  function toggleMic() {
    if (State.micPhase === "recording") {
      var jid = State.micJobId;
      State.micPhase = "processing";
      if (State.micSecTimer) { clearInterval(State.micSecTimer); State.micSecTimer = null; }
      setStrip("busy", "正在结束录音并识别…", "取消", cancelMic);
      syncReplyControls();
      if (jid) {
        xhrJson("POST", "/api/desk/voice/mac-mic/stop", { job_id: jid, cancel: false }, 8000, function () {});
      }
      return;
    }
    if (State.micPhase === "processing") return;
    stopPostPoll();
    stopAutoSync();
    State.micPhase = "processing";
    setStrip("busy", "正在启动 Mac 话筒…", "取消", cancelMic);
    syncReplyControls();
    var gen = ++State.micGen;
    xhrJson("POST", "/api/desk/voice/mac-mic/start", {
      target: "orca",
      playback: "off",
      language: "zh-CN"
    }, 10000, function (err, status, data) {
      if (gen !== State.micGen) {
        if (!err && data && data.ok) cancelMicJob(data.job_id);
        return;
      }
      if (err || !data || !data.ok || !data.job_id) {
        setStrip("error", "启动 Mac 录音失败：" + (err || (data && data.error) || "设备忙"), "关闭", function () { setStrip("idle", ""); });
        resetMicIdle();
        return;
      }
      State.micJobId = data.job_id;
      State.micPhase = "recording";
      State.micSec = 0;
      renderMicRecordingStrip();
      syncReplyControls();
      State.micSecTimer = setInterval(function () {
        State.micSec += 1;
        if (State.micPhase === "recording") {
          renderMicRecordingStrip();
          syncReplyControls();
        }
      }, 1000);
      State.micPollTimer = setTimeout(function () { pollMicJob(State.micJobId); }, MIC_POLL_MS);
    });
  }

  /* Single-canvas photo capture and incremental stroke markup */
  var mkCanvas = byId("markupCanvas");
  var mkCtx = mkCanvas.getContext("2d");

  function strokePath(pts, color, width) {
    if (!pts || pts.length < 2) return;
    var j;
    mkCtx.save();
    mkCtx.strokeStyle = color;
    mkCtx.lineWidth = width;
    mkCtx.lineCap = "round";
    mkCtx.lineJoin = "round";
    mkCtx.beginPath();
    mkCtx.moveTo(pts[0].x, pts[0].y);
    for (j = 1; j < pts.length; j++) {
      mkCtx.lineTo(pts[j].x, pts[j].y);
    }
    mkCtx.stroke();
    mkCtx.restore();
  }

  function drawMarkupScene() {
    if (!State.mkImg) {
      mkCanvas.style.display = "none";
      byId("markupHint").style.display = "block";
      byId("markupMeta").textContent = "未选图";
      byId("markupSendBtn").disabled = true;
      return;
    }
    var img = State.mkImg;
    var srcW = img.naturalWidth || img.width || 640;
    var srcH = img.naturalHeight || img.height || 480;
    var rotated = (State.mkRotation % 180) !== 0;
    var effW = rotated ? srcH : srcW;
    var effH = rotated ? srcW : srcH;
    var maxDim = Math.max(effW, effH);
    var scale = maxDim > MAX_CANVAS_EDGE ? (MAX_CANVAS_EDGE / maxDim) : 1;
    var cw = Math.max(1, Math.round(effW * scale));
    var ch = Math.max(1, Math.round(effH * scale));
    mkCanvas.width = cw;
    mkCanvas.height = ch;

    mkCtx.save();
    mkCtx.fillStyle = "#ffffff";
    mkCtx.fillRect(0, 0, cw, ch);
    mkCtx.translate(cw / 2, ch / 2);
    mkCtx.rotate((State.mkRotation * Math.PI) / 180);
    var drawW = Math.round(srcW * scale);
    var drawH = Math.round(srcH * scale);
    mkCtx.drawImage(img, -drawW / 2, -drawH / 2, drawW, drawH);
    mkCtx.restore();

    var i;
    for (i = 0; i < State.mkStrokes.length; i++) {
      var st = State.mkStrokes[i];
      strokePath(st.pts, st.color, st.width);
    }

    mkCanvas.style.display = "block";
    byId("markupHint").style.display = "none";
    byId("markupMeta").textContent = cw + "×" + ch;
    byId("markupSendBtn").disabled = State.mkBusy;
  }

  function releaseMarkupMemory() {
    State.mkImg = null;
    State.mkRotation = 0;
    State.mkStrokes = [];
    State.mkCurrent = null;
    State.mkDrawing = false;
    mkCanvas.width = 0;
    mkCanvas.height = 0;
    mkCanvas.style.display = "none";
    byId("markupHint").style.display = "block";
    byId("markupMeta").textContent = "未选图";
    byId("markupCaption").value = "";
    byId("photoFileInput").value = "";
    byId("markupSendBtn").disabled = true;
  }

  function openMarkup() {
    if (isRemoteEnv()) return;
    State.mkOpen = true;
    byId("markupOverlay").className = "mk-overlay show";
    drawMarkupScene();
  }

  function closeMarkup() {
    State.mkOpen = false;
    byId("markupOverlay").className = "mk-overlay";
    releaseMarkupMemory();
  }

  /* Full-screen media / GIF lightbox with immediate iOS 9 memory release */
  function applyMediaViewerLayout() {
    var stage = byId("mvStage");
    var fitBtn = byId("mvFitBtn");
    if (stage) {
      stage.className = "mv-stage" + (State.mvScrollMode ? " scroll-mode" : "");
      stage.scrollTop = 0;
    }
    if (fitBtn) {
      if (State.mvCanToggle) {
        fitBtn.style.display = "inline-block";
        fitBtn.textContent = State.mvScrollMode ? "整图缩放" : "纵向滚动";
      } else {
        fitBtn.style.display = "none";
      }
    }
  }

  function openMediaViewer(viewUrl, name, isGif) {
    if (!viewUrl) return;
    State.mvGen += 1;
    var myGen = State.mvGen;
    State.mvOpen = true;
    State.mvIsGif = !!isGif;
    State.mvScrollMode = false;
    State.mvCanToggle = false;
    var overlay = byId("mediaOverlay");
    var badge = byId("mvBadge");
    var title = byId("mvTitle");
    var st = byId("mvStatus");
    var img = byId("mvImg");
    var stage = byId("mvStage");
    if (badge) badge.className = "mv-badge" + (State.mvIsGif ? " show" : "");
    if (title) title.textContent = name || (State.mvIsGif ? "GIF 动图" : "查看图片");
    if (st) {
      st.textContent = State.mvIsGif ? "正在加载 GIF 动图…" : "正在加载图片…";
      st.style.display = "block";
    }
    if (img) {
      img.onload = null;
      img.onerror = null;
      img.style.display = "none";
      img.removeAttribute("src");
    }
    applyMediaViewerLayout();
    if (overlay) overlay.className = "mv-overlay show";
    if (!img) return;
    img.onload = function () {
      if (myGen !== State.mvGen || !State.mvOpen) return;
      var nw = img.naturalWidth || img.width || 0;
      var nh = img.naturalHeight || img.height || 0;
      var stageW = (stage && stage.clientWidth) ? stage.clientWidth : 720;
      var stageH = (stage && stage.clientHeight) ? stage.clientHeight : 520;
      if (!State.mvIsGif && nw > 0 && nh > nw * 1.8) {
        State.mvScrollMode = true;
        State.mvCanToggle = true;
      } else if (!State.mvIsGif && (nw > stageW * 1.05 || nh > stageH * 1.05)) {
        State.mvScrollMode = false;
        State.mvCanToggle = true;
      } else {
        State.mvScrollMode = false;
        State.mvCanToggle = false;
      }
      if (st) st.style.display = "none";
      img.style.display = "";
      applyMediaViewerLayout();
    };
    img.onerror = function () {
      if (myGen !== State.mvGen || !State.mvOpen) return;
      img.style.display = "none";
      if (st) {
        st.textContent = "图片加载失败或已失效，请点 ↻ 刷新对话";
        st.style.display = "block";
      }
    };
    img.src = viewUrl;
  }

  function closeMediaViewer() {
    State.mvGen += 1;
    State.mvOpen = false;
    State.mvIsGif = false;
    State.mvScrollMode = false;
    State.mvCanToggle = false;
    var overlay = byId("mediaOverlay");
    var img = byId("mvImg");
    var st = byId("mvStatus");
    var fitBtn = byId("mvFitBtn");
    var stage = byId("mvStage");
    if (overlay) overlay.className = "mv-overlay";
    if (img) {
      img.onload = null;
      img.onerror = null;
      img.style.display = "none";
      img.src = BLANK_GIF_URI;
      img.removeAttribute("src");
    }
    if (st) st.style.display = "none";
    if (fitBtn) fitBtn.style.display = "none";
    if (stage) {
      stage.className = "mv-stage";
      stage.scrollTop = 0;
    }
  }

  function canvasCoords(ev) {
    var rect = mkCanvas.getBoundingClientRect();
    var src = (ev.touches && ev.touches.length) ? ev.touches[0] : ev;
    return {
      x: (src.clientX - rect.left) * (mkCanvas.width / (rect.width || 1)),
      y: (src.clientY - rect.top) * (mkCanvas.height / (rect.height || 1))
    };
  }

  function mkStart(ev) {
    if (!State.mkImg || State.mkBusy) return;
    if (ev.preventDefault) ev.preventDefault();
    var pt = canvasCoords(ev);
    State.mkDrawing = true;
    State.mkCurrent = {
      color: State.mkColor,
      width: WIDTH_STEPS[State.mkWidthIdx],
      pts: [pt]
    };
    State.mkStrokes.push(State.mkCurrent);
    mkCtx.save();
    mkCtx.fillStyle = State.mkCurrent.color;
    mkCtx.beginPath();
    mkCtx.arc(pt.x, pt.y, State.mkCurrent.width / 2, 0, Math.PI * 2, false);
    mkCtx.fill();
    mkCtx.restore();
  }

  function mkMove(ev) {
    if (!State.mkDrawing || !State.mkCurrent) return;
    if (ev.preventDefault) ev.preventDefault();
    var pt = canvasCoords(ev);
    var pts = State.mkCurrent.pts;
    var prev = pts[pts.length - 1];
    pts.push(pt);
    strokePath([prev, pt], State.mkCurrent.color, State.mkCurrent.width);
  }

  function mkEnd() {
    State.mkDrawing = false;
    State.mkCurrent = null;
  }

  function handleFilePicked(ev) {
    var input = ev.target || byId("photoFileInput");
    if (!input.files || !input.files.length) return;
    var reader = new FileReader();
    reader.onload = function (loadEv) {
      var img = new Image();
      img.onload = function () {
        State.mkImg = img;
        State.mkRotation = 0;
        State.mkStrokes = [];
        drawMarkupScene();
      };
      img.onerror = function () { showInlineStatus("无法读取所选图片", true); };
      img.src = loadEv.target.result;
    };
    reader.readAsDataURL(input.files[0]);
  }

  function sendAnnotatedPhoto() {
    if (!State.mkImg || !State.activeConvId || State.mkBusy) return;
    var sid = State.activeConvId;
    var baseKey = State.latestKey;
    var caption = trim(byId("markupCaption").value);
    var dataUrl = "";
    try {
      dataUrl = mkCanvas.toDataURL("image/jpeg", 0.78);
    } catch (e) {
      showInlineStatus("导出图片失败", true);
      return;
    }
    State.mkBusy = true;
    byId("markupSendBtn").disabled = true;
    byId("markupSendBtn").textContent = "上传中…";
    xhrJson("POST", "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "/photo", {
      image_data_url: dataUrl,
      caption: caption
    }, 30000, function (err, status, data) {
      State.mkBusy = false;
      byId("markupSendBtn").textContent = "发送标注图";
      if (err || (data && data.ok === false)) {
        byId("markupSendBtn").disabled = false;
        showInlineStatus("上传失败：" + (err || (data && data.error) || ""), true);
        return;
      }
      closeMarkup();
      showInlineStatus("标注图已发送", false);
      schedulePostPoll(sid, baseKey, false);
    });
  }

  /* iOS 9.3.5 overscroll white-screen guard (zero extra timers or reflows) */
  function hasClass(el, name) {
    return !!(el && el.className && typeof el.className === "string" && (" " + el.className + " ").indexOf(" " + name + " ") !== -1);
  }

  function findScrollAncestor(node) {
    var cur = node;
    while (cur && cur !== document.body) {
      if (cur.id === "readerScroll" || cur.id === "convList" || cur.id === "rightRail" || cur.id === "markupStage" || cur.id === "mvStage" || hasClass(cur, "tbl-wrap") || (cur.tagName && cur.tagName.toLowerCase() === "pre")) {
        return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  }

  function preventBounceTouchStart(el) {
    if (!el || !el.addEventListener) return;
    el.addEventListener("touchstart", function () {
      var top = el.scrollTop;
      var total = el.scrollHeight;
      var view = el.offsetHeight;
      if (total <= view) return;
      if (top <= 0) {
        el.scrollTop = 1;
      } else if (top + view >= total) {
        el.scrollTop = total - view - 1;
      }
    }, false);
  }

  function bindOverscrollGuard() {
    preventBounceTouchStart(byId("readerScroll"));
    preventBounceTouchStart(byId("convList"));
    preventBounceTouchStart(byId("mvStage"));
    if (!document.addEventListener) return;
    document.addEventListener("touchmove", function (ev) {
      var e = ev || window.event;
      if (!e || e.target === mkCanvas || (e.target && (e.target.id === "drScopeInput" || e.target.id === "hpInput"))) return;
      var sc = findScrollAncestor(e.target);
      if (!sc) {
        if (e.preventDefault) e.preventDefault();
        return;
      }
      if ((sc.id === "readerScroll" || sc.id === "convList" || sc.id === "rightRail" || sc.id === "mvStage") && sc.scrollHeight <= sc.offsetHeight) {
        if (e.preventDefault) e.preventDefault();
      }
    }, false);
  }

  function setRailPullHint(mode, text) {
    if (State.railPullTimer) {
      clearTimeout(State.railPullTimer);
      State.railPullTimer = null;
    }
    var el = byId("railPullHint");
    if (!el) return;
    var nextCls = "rail-pull";
    if (mode === "pull") {
      nextCls = "rail-pull show";
    } else if (mode === "ready" || mode === "busy" || mode === "done" || mode === "err") {
      nextCls = "rail-pull show " + mode;
    }
    var nextTxt = mode ? (text || "") : "";
    if (el.className !== nextCls) el.className = nextCls;
    if (el.textContent !== nextTxt) el.textContent = nextTxt;
  }

  function triggerRailPullRefresh() {
    if (!ORCA_ENABLED || State.railPullBusy) return;
    State.railPullBusy = true;
    setRailPullHint("busy", "正在刷新列表…");
    loadConvs(true, true, "", 0, function (ok, errMsg) {
      State.railPullBusy = false;
      if (ok) {
        State.updatedConvMap = {};
        State.otherUpdatedCount = 0;
        if (State.globalActivityAt > 0) {
          State.listSeenTs = State.globalActivityAt;
          State.lastConvsRefreshTs = State.globalActivityAt;
        }
        renderLeftBadge();
        renderRail();
        setRailPullHint("done", "✓ 列表已更新");
        State.railPullTimer = setTimeout(function () {
          setRailPullHint("", "");
        }, 650);
      } else {
        setRailPullHint("err", "刷新失败：" + (errMsg || "离线"));
        State.railPullTimer = setTimeout(function () {
          setRailPullHint("", "");
        }, 1600);
      }
    });
  }

  function bindRailPullRefresh() {
    var list = byId("convList");
    if (!list || !list.addEventListener) return;
    var tracking = false;
    var startX = 0;
    var startY = 0;
    var armed = false;
    var visual = "";

    function clearPullVisual() {
      armed = false;
      if (visual) {
        visual = "";
        setRailPullHint("", "");
      }
    }

    function finishPull(isCancel) {
      if (!tracking) return;
      var shouldTrigger = !isCancel && armed;
      tracking = false;
      armed = false;
      visual = "";
      if (shouldTrigger) {
        triggerRailPullRefresh();
      } else {
        setRailPullHint("", "");
      }
    }

    list.addEventListener("touchstart", function (ev) {
      var e = ev || window.event;
      if (!ORCA_ENABLED || State.railPullBusy || !e || !e.touches || e.touches.length !== 1) {
        tracking = false;
        return;
      }
      if (list.scrollTop > 2) {
        tracking = false;
        return;
      }
      tracking = true;
      armed = false;
      visual = "";
      startX = e.touches[0].clientX;
      startY = e.touches[0].clientY;
    }, false);

    list.addEventListener("touchmove", function (ev) {
      if (!tracking) return;
      var e = ev || window.event;
      if (!e || !e.touches || e.touches.length !== 1) {
        tracking = false;
        clearPullVisual();
        return;
      }
      var dx = e.touches[0].clientX - startX;
      var dy = e.touches[0].clientY - startY;
      if (dy <= 0) {
        if (!visual) {
          tracking = false;
          return;
        }
        if (e.preventDefault) e.preventDefault();
        clearPullVisual();
        return;
      }
      if (!visual && Math.abs(dx) > dy) {
        tracking = false;
        return;
      }
      if (e.preventDefault) e.preventDefault();
      if (dy >= RAIL_PULL_TRIGGER_PX) {
        armed = true;
        if (visual !== "ready") {
          visual = "ready";
          setRailPullHint("ready", "↻ 松手刷新列表");
        }
      } else if (dy >= RAIL_PULL_SHOW_PX) {
        armed = false;
        if (visual !== "pull") {
          visual = "pull";
          setRailPullHint("pull", "↓ 下拉刷新列表");
        }
      } else {
        clearPullVisual();
      }
    }, false);

    list.addEventListener("touchend", function () {
      finishPull(false);
    }, false);

    list.addEventListener("touchcancel", function () {
      finishPull(true);
    }, false);
  }

  function handleRefresh() {
    resetAllActionArms();
    State.updatedConvMap = {};
    State.otherUpdatedCount = 0;
    if (State.globalActivityAt > 0) {
      State.listSeenTs = State.globalActivityAt;
      State.lastConvsRefreshTs = State.globalActivityAt;
    }
    renderLeftBadge();
    loadEnvs(true);
    loadConvs(true);
    if (State.activeConvId) {
      State.loadedEarlier = false;
      State.postWatchMuted = false;
      State.hasUnreadInCurrent = false;
      renderBotControls();
      fetchConversation(State.activeConvId, "initial", null);
      if (!isRemoteEnv()) syncSuggestContext(State.activeConvId);
      showInlineStatus("已刷新", false);
    }
  }

  function onPageWake() {
    if (isPageHidden()) return;
    if (!ORCA_ENABLED || !State.activeConvId || State.postPollTimer || State.autoSyncInFlight) return;
    scheduleAutoSync(400);
  }

  /* Bind events */
  byId("leftRailHandle").onclick = function () { setRailOpen(true); };
  byId("railCollapseBtn").onclick = function () { setRailOpen(false); };
  byId("railMask").onclick = function () { setRailOpen(false); };
  byId("rightRailHandle").onclick = function () { setRightRailOpen(true); };
  byId("rightRailCollapseBtn").onclick = function () { setRightRailOpen(false); };
  byId("topCollapseBtn").onclick = function () { setTopCollapsed(true); };
  byId("topExpandBtn").onclick = function () { setTopCollapsed(false); };

  var rfBtns = byId("railFilters").querySelectorAll("[data-rf]");
  var i;
  for (i = 0; i < rfBtns.length; i++) {
    rfBtns[i].onclick = function () {
      var val = this.getAttribute("data-rf");
      var j;
      State.railFilter = val;
      for (j = 0; j < rfBtns.length; j++) {
        rfBtns[j].className = "rf-btn" + (rfBtns[j].getAttribute("data-rf") === val ? " active" : "");
      }
      renderRail();
    };
  }

  byId("fontDecBtn").onclick = function () {
    if (State.fontIdx > 0) { State.fontIdx -= 1; savePrefs(); applyFont(); }
  };
  byId("fontIncBtn").onclick = function () {
    if (State.fontIdx < FONT_STEPS.length - 1) { State.fontIdx += 1; savePrefs(); applyFont(); }
  };
  byId("themeBtn").onclick = function () { State.dark = !State.dark; savePrefs(); applyTheme(); };

  byId("readerScroll").onscroll = updateBotBtn;
  byId("topBtn").onclick = scrollToTop;
  byId("lastAiBtn").onclick = scrollToLastAiStart;
  byId("botBtn").onclick = scrollToBottom;
  byId("refreshBtn").onclick = handleRefresh;
  byId("suggCycleBtn").onclick = function () {
    if (State.suggestions.length > 1) {
      State.suggIdx = (State.suggIdx + 1) % State.suggestions.length;
      syncReplyControls();
    }
  };
  byId("earlierBtn").onclick = function () {
    if (State.activeConvId && State.hasMore) fetchConversation(State.activeConvId, "earlier", null);
  };
  byId("compactBtn").onclick = handleCompact;
  byId("clearBtn").onclick = handleClear;
  byId("tidyBtn").onclick = handleTidy;
  byId("deepReviewBtn").onclick = openDeepReviewModal;
  byId("drCloseBtn").onclick = closeDeepReviewModal;
  byId("drCancelBtn").onclick = closeDeepReviewModal;
  byId("drGoBtn").onclick = launchDeepReview;
  byId("drOverlay").onclick = function (ev) {
    var e = ev || window.event;
    if (e && e.target === byId("drOverlay")) closeDeepReviewModal();
  };
  var syncDrEngineBtns = bindDrButtons("drEngines", "data-agent", "drAgent");
  var syncDrEffortBtns = bindDrButtons("drEfforts", "data-effort", "drEffort");
  byId("drScopeInput").onkeydown = function (ev) {
    var e = ev || window.event;
    if (e && (e.keyCode === 13 || e.key === "Enter")) {
      if (e.preventDefault) e.preventDefault();
      launchDeepReview();
    }
  };
  byId("helperBtn").onclick = openHelperModal;
  byId("hpCloseBtn").onclick = closeHelperModal;
  byId("hpCancelBtn").onclick = closeHelperModal;
  byId("hpGoBtn").onclick = dispatchHelper;
  byId("hpOverlay").onclick = function (ev) {
    var e = ev || window.event;
    if (e && e.target === byId("hpOverlay")) closeHelperModal();
  };
  byId("hpAutoSwitchBtn").onclick = function () {
    State.hpAutoSwitch = !State.hpAutoSwitch;
    syncHpControls();
  };
  byId("hpInput").oninput = function () {
    State.hpPickedIdx = -1;
    renderHpPrompts();
    syncHpControls();
  };
  byId("hpInput").onkeydown = function (ev) {
    var e = ev || window.event;
    if (e && (e.keyCode === 13 || e.key === "Enter")) {
      if (e.preventDefault) e.preventDefault();
      dispatchHelper();
    }
  };

  byId("micBtn").onclick = toggleMic;
  byId("photoBtn").onclick = openMarkup;
  byId("replyInput").oninput = function () {
    if (State.micPhase === "review" && !trim(this.value)) {
      State.micPhase = "idle";
      setStrip("idle", "");
    }
    syncReplyControls();
  };
  byId("replyInput").onkeydown = function (ev) {
    var e = ev || window.event;
    if (e && (e.keyCode === 13 || e.key === "Enter")) {
      if (e.preventDefault) e.preventDefault();
      sendTextReply();
    }
  };
  byId("sendBtn").onclick = sendTextReply;

  byId("photoFileInput").onchange = handleFilePicked;
  byId("mkRedBtn").onclick = function () {
    State.mkColor = "#d93025";
    byId("mkRedBtn").className = "mk-tool-btn active";
    byId("mkBlackBtn").className = "mk-tool-btn";
  };
  byId("mkBlackBtn").onclick = function () {
    State.mkColor = "#1f2328";
    byId("mkBlackBtn").className = "mk-tool-btn active";
    byId("mkRedBtn").className = "mk-tool-btn";
  };
  byId("mkWidthBtn").onclick = function () {
    State.mkWidthIdx = (State.mkWidthIdx + 1) % WIDTH_STEPS.length;
    this.textContent = "粗细: " + WIDTH_LABELS[State.mkWidthIdx];
  };
  byId("mkRotateBtn").onclick = function () {
    if (!State.mkImg) return;
    State.mkRotation = (State.mkRotation + 90) % 360;
    State.mkStrokes = [];
    drawMarkupScene();
  };
  byId("mkUndoBtn").onclick = function () {
    if (!State.mkImg) return;
    State.mkStrokes.pop();
    drawMarkupScene();
  };
  byId("mkClearBtn").onclick = function () {
    if (!State.mkImg) return;
    State.mkStrokes = [];
    drawMarkupScene();
  };
  byId("mkCloseBtn").onclick = closeMarkup;
  byId("markupSendBtn").onclick = sendAnnotatedPhoto;
  byId("mvCloseBtn").onclick = closeMediaViewer;
  byId("mvFitBtn").onclick = function () {
    if (!State.mvCanToggle) return;
    State.mvScrollMode = !State.mvScrollMode;
    applyMediaViewerLayout();
  };
  byId("mvStage").onclick = function (ev) {
    var e = ev || window.event;
    if (e && e.target === byId("mvStage")) closeMediaViewer();
  };

  var streamEl = byId("msgStream");
  if (streamEl) {
    streamEl.onclick = function (ev) {
      var e = ev || window.event;
      var node = e ? (e.target || e.srcElement) : null;
      while (node && node !== streamEl) {
        if (node.getAttribute) {
          var vUrl = node.getAttribute("data-view-url");
          if (vUrl) {
            var mName = node.getAttribute("data-media-name") || "";
            var isGif = node.getAttribute("data-is-gif") === "1";
            openMediaViewer(vUrl, mName, isGif);
            return;
          }
        }
        node = node.parentNode;
      }
    };
    if (streamEl.addEventListener) {
      streamEl.addEventListener("error", function (ev) {
        var e = ev || window.event;
        var tgt = e ? (e.target || e.srcElement) : null;
        if (!tgt || !hasClass(tgt, "media-thumb")) return;
        var frame = tgt.parentNode;
        var card = frame ? frame.parentNode : null;
        if (card && hasClass(card, "media-card") && !hasClass(card, "err")) {
          card.className = card.className + " err";
        }
        if (frame && hasClass(frame, "media-frame")) {
          frame.textContent = "图片暂不可用";
        }
      }, true);
    }
  }

  mkCanvas.ontouchstart = mkStart;
  mkCanvas.ontouchmove = mkMove;
  mkCanvas.ontouchend = mkEnd;
  mkCanvas.ontouchcancel = mkEnd;
  mkCanvas.onmousedown = mkStart;
  mkCanvas.onmousemove = mkMove;
  window.onmouseup = mkEnd;

  if (document.addEventListener) {
    document.addEventListener("visibilitychange", onPageWake, false);
    document.addEventListener("webkitvisibilitychange", onPageWake, false);
  }
  if (window.addEventListener) {
    window.addEventListener("focus", onPageWake, false);
  }

  /* Initial boot */
  loadPrefs();
  applyTheme();
  applyFont();
  applyRail();
  applyRightRail();
  syncReplyControls();
  bindOverscrollGuard();
  bindRailPullRefresh();
  loadEnvs(false);
  loadConvs(false);
  if (ORCA_ENABLED && State.activeConvId) {
    State.initialDetailSent = true;
    fetchConversation(State.activeConvId, "initial", null);
    syncSuggestContext(State.activeConvId);
  }
})();
