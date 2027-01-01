/* Strict ES5 client for /desk (iPad mini 2, iOS 12.5.8 Safari). */
(function () {
  var CFG = window.__DESK_CONFIG__ || {};
  var ORCA_ENABLED = !!CFG.orcaEnabled;
  var DEFAULT_QUICK = CFG.quickQueries || [];
  var MODE_KEY = "desk-console-mode";
  var SUGG_COLLAPSE_KEY = "desk-console-sugg-collapsed";
  var ORCA_FONT_KEY = "desk-console-orca-font";
  var ORCA_FONT_STEPS = [11, 12.5, 14, 16, 18, 20, 22];

  var State = {
    activeMode: "ha",
    dimmed: false,
    roomsSeq: -1,
    roomsData: null,
    activeRoomId: "overview",
    primaryCamId: "",
    primaryCamName: "摄像机 N1",
    camMap: {},
    modalCamId: "",
    modalCamName: "",
    modalReqGen: 0,
    orcaEnvs: [{ id: "local", name: "本机", short_label: "本机", is_local: true }],
    activeOrcaEnv: "local",
    activeOrcaEnvLabel: "本机",
    orcaEnvGen: 0,
    orcaConvs: [],
    orcaWaitingCount: 0,
    orcaWorkingCount: 0,
    activeConvId: "",
    activeConvMeta: null,
    activeConvFilter: "all",
    orcaMessages: [],
    orcaHasMore: false,
    orcaNextBefore: "",
    orcaSyncKey: "",
    orcaLoadedEarlier: false,
    orcaSqliteCtxPct: null,
    orcaDetailGen: 0,
    suggestSeq: -1,
    lastSuggest: null,
    suggestSyncing: false,
    suggestSyncGen: 0,
    suggCollapsed: false,
    compactArmed: false,
    compactArmTimer: null,
    compactBusy: false,
    clearArmed: false,
    clearArmTimer: null,
    clearBusy: false,
    tidyArmed: false,
    tidyArmTimer: null,
    tidyBusy: false,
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
    orcaFontIdx: 1,
    lastRoomsPollAt: 0,
    lastOrcaListPollAt: 0,
    lastOrcaDetailPollAt: 0
  };

  if (ORCA_ENABLED) {
    try {
      var savedMode = window.localStorage.getItem(MODE_KEY);
      if (savedMode === "ha" || savedMode === "orca") {
        State.activeMode = savedMode;
      }
    } catch (e) {}
  }
  try {
    State.suggCollapsed = window.localStorage.getItem(SUGG_COLLAPSE_KEY) === "1";
  } catch (e2) {}
  try {
    var savedFont = parseInt(window.localStorage.getItem(ORCA_FONT_KEY), 10);
    if (!isNaN(savedFont) && savedFont >= 0 && savedFont < ORCA_FONT_STEPS.length) {
      State.orcaFontIdx = savedFont;
    }
  } catch (e3) {}

  var Util = {
    byId: function (id) { return document.getElementById(id); },
    pad2: function (n) { return (n < 10 ? "0" : "") + n; },
    nowHms: function () {
      var d = new Date();
      return Util.pad2(d.getHours()) + ":" + Util.pad2(d.getMinutes()) + ":" + Util.pad2(d.getSeconds());
    },
    escHtml: function (s) {
      return String(s || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    },
    renderSimpleMd: function (raw) {
      var safe = Util.escHtml(raw || "");
      var bt = String.fromCharCode(96);
      var codeRe = new RegExp(bt + "([^" + bt + "]+)" + bt, "g");
      safe = safe.replace(codeRe, "<code>$1</code>");
      safe = safe.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
      safe = safe.replace(/\r?\n/g, "<br>");
      return safe;
    },
    trim: function (s) {
      return String(s || "").replace(/^\s+|\s+$/g, "");
    },
    isStandalone: function () {
      if (window.navigator && window.navigator.standalone === true) return true;
      try {
        if (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) return true;
      } catch (e) {}
      return false;
    },
    canRequestFs: function () {
      var el = document.documentElement;
      return !!(el && (el.requestFullscreen || el.webkitRequestFullscreen));
    }
  };

  var Api = {
    json: function (method, url, payload, timeoutMs, cb) {
      var xhr = new XMLHttpRequest();
      xhr.open(method, url, true);
      xhr.timeout = timeoutMs || 8000;
      if (payload !== null && payload !== undefined) {
        xhr.setRequestHeader("Content-Type", "application/json; charset=utf-8");
      }
      xhr.onreadystatechange = function () {
        if (xhr.readyState !== 4) return;
        var status = xhr.status || 0;
        if (status === 304) { cb(null, 304, null); return; }
        var data = null;
        if (xhr.responseText) {
          try { data = JSON.parse(xhr.responseText); } catch (e) { data = null; }
        }
        if (status >= 200 && status < 300) {
          cb(null, status, data);
        } else {
          var snippet = "";
          if (xhr.responseText) {
            snippet = String(xhr.responseText).replace(/^\s+|\s+$/g, "").replace(/\s+/g, " ").slice(0, 100);
          }
          var msg = (data && (data.error || data.detail))
            ? (data.error || data.detail)
            : ("HTTP " + status + (snippet ? (" " + snippet) : ""));
          cb(msg, status, data);
        }
      };
      xhr.ontimeout = function () { cb("请求超时", 0, null); };
      xhr.onerror = function () { cb("网络连接失败", 0, null); };
      xhr.send((payload !== null && payload !== undefined) ? JSON.stringify(payload) : null);
    }
  };

  var CamView = {
    entry: function (eid) {
      if (!eid) return null;
      if (!State.camMap[eid]) {
        State.camMap[eid] = {
          cachedUrl: "",
          label: "",
          busy: false,
          healthy: true,
          errorText: "",
          lastSnapTs: 0,
          lastSnapAt: "",
          tempFailed: false
        };
      }
      return State.camMap[eid];
    },
    cachedApiUrl: function (eid, stamp) {
      return "/api/desk/camera/" + encodeURIComponent(eid) + "?cached=1&t=" + (stamp || 1);
    },
    freshApiUrl: function (eid, stamp) {
      return "/api/desk/camera/" + encodeURIComponent(eid) + "?t=" + (stamp || Date.now());
    },
    shortErr: function (raw) {
      var txt = Util.trim(raw);
      if (!txt) return "HA 异常";
      if (txt.length > 36) return txt.slice(0, 36) + "…";
      return txt;
    },
    tagText: function (rec) {
      if (!rec) return { text: "点击小图抓拍", err: false };
      if (rec.busy) return { text: "抓拍中…", err: false };
      if (rec.tempFailed || !rec.healthy) {
        var prefix = rec.tempFailed ? "抓拍失败" : "HA 异常";
        if (rec.lastSnapAt) {
          return { text: prefix + " · 上次 " + rec.lastSnapAt, err: true };
        }
        return { text: prefix + " · " + CamView.shortErr(rec.errorText), err: true };
      }
      if (rec.label) return { text: rec.label, err: false };
      if (rec.lastSnapAt) return { text: "上次抓拍 " + rec.lastSnapAt, err: false };
      return { text: "点击小图抓拍", err: false };
    },
    applyThumbDom: function (imgId, placeholderId, tagId, eid) {
      var img = Util.byId(imgId);
      var ph = Util.byId(placeholderId);
      var tag = Util.byId(tagId);
      if (!img) return;
      var rec = CamView.entry(eid);
      if (rec && rec.cachedUrl) {
        if (img.getAttribute("data-src-url") !== rec.cachedUrl) {
          img.setAttribute("data-src-url", rec.cachedUrl);
          img.src = rec.cachedUrl;
        }
        img.style.display = "block";
        if (ph) ph.style.display = "none";
      } else {
        img.style.display = "none";
        if (ph) ph.style.display = "block";
      }
      if (tag) {
        var info = CamView.tagText(rec);
        tag.textContent = info.text;
        tag.className = info.err ? "cam-inline-tag err" : "cam-inline-tag";
      }
    },
    paintAllThumbs: function (eid) {
      if (!eid) return;
      if (eid === State.primaryCamId) {
        CamView.applyThumbDom("rightCamImg", "rightCamPlaceholder", "rightCamTag", eid);
      }
      var inlineImg = Util.byId("inlineCamImg");
      if (inlineImg && inlineImg.getAttribute("data-eid") === eid) {
        CamView.applyThumbDom("inlineCamImg", "inlineCamPlaceholder", "inlineCamTag", eid);
      }
    },
    syncFromRooms: function (cams) {
      var list = cams || [];
      var primary = list.length > 0 ? list[0] : null;
      State.primaryCamId = primary ? primary.entity_id : "";
      State.primaryCamName = primary ? (primary.name || primary.entity_id) : "摄像机 N1";
      var card = Util.byId("rightCamCard");
      card.style.display = State.primaryCamId ? "block" : "none";
      Util.byId("rightCamName").textContent = State.primaryCamName;

      var i;
      for (i = 0; i < list.length; i++) {
        var cam = list[i];
        var rec = CamView.entry(cam.entity_id);
        rec.healthy = (cam.healthy !== false);
        rec.errorText = cam.last_error || cam.last_snapshot_error || "";
        var snapTs = cam.last_snapshot_ts || 0;
        var snapAt = cam.last_snapshot_at || "";
        if (snapTs > 0 && (!rec.cachedUrl || snapTs > rec.lastSnapTs)) {
          rec.lastSnapTs = snapTs;
          rec.lastSnapAt = snapAt;
          rec.cachedUrl = CamView.cachedApiUrl(cam.entity_id, snapTs);
          if (!rec.tempFailed && rec.healthy) {
            rec.label = snapAt ? ("上次抓拍 " + snapAt) : "上次抓拍";
          }
        } else if (snapAt && !rec.lastSnapAt) {
          rec.lastSnapAt = snapAt;
        }
        CamView.paintAllThumbs(cam.entity_id);
      }
    },
    refreshInline: function (eid) {
      var targetEid = eid || State.primaryCamId;
      if (!targetEid) return;
      var rec = CamView.entry(targetEid);
      if (rec.busy) return;
      var stamp = Date.now();
      rec.busy = true;
      rec.tempFailed = false;
      CamView.paintAllThumbs(targetEid);

      var loader = new Image();
      loader.onload = function () {
        rec.busy = false;
        rec.healthy = true;
        rec.errorText = "";
        rec.tempFailed = false;
        rec.lastSnapTs = Math.floor(stamp / 1000);
        rec.lastSnapAt = Util.nowHms();
        rec.label = "抓拍 " + rec.lastSnapAt;
        rec.cachedUrl = CamView.cachedApiUrl(targetEid, stamp);
        CamView.paintAllThumbs(targetEid);
      };
      loader.onerror = function () {
        rec.busy = false;
        rec.tempFailed = true;
        CamView.paintAllThumbs(targetEid);
        Poll.rooms(true);
      };
      loader.src = CamView.freshApiUrl(targetEid, stamp);
    },
    openModal: function (eid, label) {
      var targetEid = eid || State.primaryCamId;
      if (!targetEid) return;
      var camName = label || State.primaryCamName;
      State.modalCamId = targetEid;
      State.modalCamName = camName;
      State.modalReqGen += 1;
      var myGen = State.modalReqGen;

      var rec = CamView.entry(targetEid);
      var modal = Util.byId("camModal");
      var img = Util.byId("camFullImg");
      var emptyHint = Util.byId("camEmptyHint");
      var timeEl = Util.byId("camTime");
      var refreshBtn = Util.byId("camRefreshBtn");

      modal.className = "overlay cam-modal show";
      img.setAttribute("data-eid", targetEid);
      if (rec.cachedUrl) {
        img.src = rec.cachedUrl;
        img.style.display = "block";
        emptyHint.style.display = "none";
      } else {
        img.style.display = "none";
        img.removeAttribute("src");
        emptyHint.style.display = "block";
        emptyHint.textContent = "正在尝试抓拍最新画面…";
      }
      refreshBtn.disabled = true;
      var waitNote = rec.lastSnapAt ? ("（当前显示 " + rec.lastSnapAt + " 缓存）") : "";
      timeEl.textContent = camName + " · 正在抓拍…" + waitNote;

      var stamp = Date.now();
      var loader = new Image();
      loader.onload = function () {
        rec.healthy = true;
        rec.errorText = "";
        rec.tempFailed = false;
        rec.lastSnapTs = Math.floor(stamp / 1000);
        rec.lastSnapAt = Util.nowHms();
        rec.label = "抓拍 " + rec.lastSnapAt;
        rec.cachedUrl = CamView.cachedApiUrl(targetEid, stamp);
        CamView.paintAllThumbs(targetEid);
        if (myGen !== State.modalReqGen || State.modalCamId !== targetEid) return;
        img.src = rec.cachedUrl;
        img.style.display = "block";
        emptyHint.style.display = "none";
        timeEl.textContent = camName + " · 快照 " + rec.lastSnapAt;
        refreshBtn.disabled = false;
      };
      loader.onerror = function () {
        rec.tempFailed = true;
        CamView.paintAllThumbs(targetEid);
        if (myGen !== State.modalReqGen || State.modalCamId !== targetEid) return;
        var reason = rec.errorText || "HA 返回异常";
        if (rec.cachedUrl) {
          timeEl.textContent = camName + " · 抓拍失败：" + reason + "（保留上次画面）";
        } else {
          emptyHint.style.display = "block";
          emptyHint.textContent = "抓拍失败：" + reason;
          timeEl.textContent = camName + " · 抓拍失败：" + reason;
        }
        refreshBtn.disabled = false;
        Poll.rooms(true);
      };
      loader.src = CamView.freshApiUrl(targetEid, stamp);
    },
    closeModal: function () {
      var modal = Util.byId("camModal");
      if (modal.className.indexOf("show") === -1) return;
      State.modalReqGen += 1;
      State.modalCamId = "";
      modal.className = "overlay cam-modal";
      var img = Util.byId("camFullImg");
      img.style.display = "none";
      img.removeAttribute("src");
    }
  };

  var HaView = {
    findRoom: function (id) {
      var rooms = (State.roomsData && State.roomsData.rooms) ? State.roomsData.rooms : [];
      var i;
      for (i = 0; i < rooms.length; i++) {
        if (rooms[i].id === id) return rooms[i];
      }
      return null;
    },
    findCamera: function (eid) {
      var cams = (State.roomsData && State.roomsData.cameras) ? State.roomsData.cameras : [];
      var i;
      for (i = 0; i < cams.length; i++) {
        if (cams[i].entity_id === eid) return cams[i];
      }
      return null;
    },
    updateTopSummary: function () {
      if (!State.roomsData) return;
      Util.byId("topWeather").textContent = State.roomsData.weather || "";
      var activeCount = (State.roomsData.active_devices || []).length;
      var chip = Util.byId("haStatusChip");
      var dot = Util.byId("haDot");
      if (!State.roomsData.ok) {
        chip.className = "status-chip alert";
        dot.className = "dot red";
        Util.byId("haTopSummary").textContent = "HA 离线";
      } else {
        chip.className = "status-chip";
        dot.className = "dot";
        Util.byId("haTopSummary").textContent = "HA · " + activeCount + " 项开启";
      }
      var dimParts = [];
      if (State.roomsData.weather) dimParts.push(State.roomsData.weather);
      dimParts.push(activeCount + " 项设备开启");
      if (ORCA_ENABLED && State.orcaWaitingCount > 0) {
        dimParts.push(State.orcaWaitingCount + " 个 Orca 待回复");
      }
      Util.byId("dimSummary").textContent = dimParts.join(" · ");
    },
    toggleDevice: function (entityId, cardEl) {
      if (!entityId) return;
      if (cardEl) {
        cardEl.disabled = true;
        cardEl.className = cardEl.className + " busy";
      }
      Api.json("POST", "/api/desk/ha/toggle", { entity_id: entityId, action: "toggle" }, 12000, function (err, status, data) {
        if (err) {
          if (cardEl) {
            cardEl.disabled = false;
            cardEl.className = cardEl.className.replace(" busy", "");
          }
          Util.byId("haQaMeta").textContent = "控制失败：" + err;
          return;
        }
        if (data && data.rooms) {
          State.roomsData = data.rooms;
          if (data.rooms.seq !== undefined) State.roomsSeq = data.rooms.seq;
          HaView.renderAll();
        } else {
          Poll.rooms(true);
        }
      });
    },
    createDevCard: function (dev, showRoomPrefix) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = dev.on ? "dev-card on" : "dev-card";
      var subText = showRoomPrefix ? (dev.area_name + " · " + dev.kind) : dev.kind;
      var stText = dev.on ? (dev.on_text || "开启") : (dev.off_text || "关闭");
      btn.innerHTML =
        '<div class="dev-info"><div class="dev-name">' + Util.escHtml(dev.name) + '</div>' +
        '<div class="dev-sub">' + Util.escHtml(subText) + '</div></div>' +
        '<span class="dev-switch">' + Util.escHtml(stText) + '</span>';
      btn.onclick = function () { HaView.toggleDevice(dev.entity_id, btn); };
      return btn;
    },
    renderRoomList: function () {
      var box = Util.byId("haRoomList");
      box.innerHTML = "";
      var rooms = (State.roomsData && State.roomsData.rooms) ? State.roomsData.rooms : [];
      Util.byId("roomCountSub").textContent = rooms.length + " 区";

      var actives = (State.roomsData && State.roomsData.active_devices) ? State.roomsData.active_devices : [];
      var ov = document.createElement("button");
      ov.type = "button";
      ov.className = "room-btn pinned" + (State.activeRoomId === "overview" ? " active" : "");
      var ovBadgeCls = actives.length > 0 ? "room-badge on" : "room-badge";
      ov.innerHTML =
        '<div class="room-btn-top"><span>★ 全屋重要提示</span><span class="' + ovBadgeCls + '">' + actives.length + '开</span></div>' +
        '<div class="room-btn-bot"><span>微环境与温度概览</span><span>' + (State.roomsData && State.roomsData.updated_at ? State.roomsData.updated_at : "") + '</span></div>';
      ov.onclick = function () { State.activeRoomId = "overview"; HaView.renderAll(); };
      box.appendChild(ov);

      var i;
      for (i = 0; i < rooms.length; i++) {
        (function (r) {
          var b = document.createElement("button");
          b.type = "button";
          b.className = "room-btn" + (State.activeRoomId === r.id ? " active" : "");
          var badge = "";
          if (r.has_camera) {
            var camInfo = HaView.findCamera(r.camera_entity_id);
            if (camInfo && camInfo.healthy === false) {
              badge = '<span class="room-badge err">异常</span>';
            } else {
              badge = '<span class="room-badge cam">抓拍</span>';
            }
          } else if (r.on_count > 0) {
            badge = '<span class="room-badge on">' + r.on_count + '开</span>';
          }
          var tempTxt = r.temp ? (r.temp + (r.hum ? (" · " + r.hum) : "")) : (r.has_camera ? "摄像机" : "--");
          b.innerHTML =
            '<div class="room-btn-top"><span>' + Util.escHtml(r.name) + '</span>' + badge + '</div>' +
            '<div class="room-btn-bot"><span>' + Util.escHtml(tempTxt) + '</span><span>' + r.device_count + ' 设备</span></div>';
          b.onclick = function () { State.activeRoomId = r.id; HaView.renderAll(); };
          box.appendChild(b);
        })(rooms[i]);
      }
    },
    renderCenter: function () {
      var box = Util.byId("haCenterContent");
      var titleEl = Util.byId("centerTitle");
      var subEl = Util.byId("centerSub");
      box.innerHTML = "";
      if (!State.roomsData) {
        box.innerHTML = '<div class="empty-note">正在读取 HA 房间与设备…</div>';
        return;
      }

      if (State.activeRoomId !== "overview") {
        var r = HaView.findRoom(State.activeRoomId);
        if (!r) {
          State.activeRoomId = "overview";
        } else {
          titleEl.textContent = r.name + " · 语音暴露设备";
          subEl.textContent = r.device_count + " 个在线设备 · 点击切换开关";

          var hero = document.createElement("div");
          hero.className = "room-hero";
          var countPill = r.on_count > 0
            ? '<span class="pill warn">' + r.on_count + ' 项开启</span>'
            : '<span class="pill ok">全关</span>';
          var tempHtml = r.temp
            ? '<div class="room-hero-temp">' + Util.escHtml(r.temp.replace(/°C$/, "")) + '<small>°C</small></div>'
            : "";
          hero.innerHTML =
            '<div><div class="room-hero-title">' + Util.escHtml(r.name) + countPill + '</div>' +
            '<div class="room-hero-meta">' + Util.escHtml(r.meta || "") + '</div></div>' + tempHtml;
          box.appendChild(hero);

          if (r.has_camera && r.camera_entity_id) {
            var camWrap = document.createElement("div");
            camWrap.className = "cam-inline-wrap";
            camWrap.innerHTML =
              '<button type="button" class="cam-inline-card" id="inlineCamSnapBtn" title="点击直接在小框内刷新">' +
                '<svg id="inlineCamPlaceholder" viewBox="0 0 460 148" width="100%" height="100%" preserveAspectRatio="xMidYMid slice" aria-hidden="true">' +
                  '<rect width="460" height="148" fill="#1e2228"/>' +
                  '<rect x="172" y="12" width="116" height="118" fill="#2c2622" stroke="#47413c" stroke-width="2"/>' +
                  '<rect x="180" y="18" width="100" height="104" fill="#3e342c"/>' +
                  '<circle cx="264" cy="70" r="3.5" fill="#d9b282"/>' +
                  '<rect x="0" y="124" width="460" height="24" fill="#17191d"/>' +
                '</svg>' +
                '<img id="inlineCamImg" class="cam-thumb-img" alt="房间摄像机快照" data-eid="' + Util.escHtml(r.camera_entity_id) + '">' +
                '<span class="cam-inline-tag" id="inlineCamTag">点击小图抓拍</span>' +
              '</button>' +
              '<div class="cam-quick-foot"><span>' + Util.escHtml(r.name + "摄像机") + '</span>' +
                '<button type="button" class="cam-modal-btn" id="inlineCamModalBtn">点击拍照 ›</button></div>';
            box.appendChild(camWrap);
            CamView.applyThumbDom("inlineCamImg", "inlineCamPlaceholder", "inlineCamTag", r.camera_entity_id);
            Util.byId("inlineCamSnapBtn").onclick = function () { CamView.refreshInline(r.camera_entity_id); };
            Util.byId("inlineCamModalBtn").onclick = function () { CamView.openModal(r.camera_entity_id, r.name + "摄像机"); };
          }

          var dSec = document.createElement("div");
          dSec.className = "sec-block";
          dSec.innerHTML = '<div class="sec-title"><span>可控设备</span><span>' + Util.escHtml(r.name) + '</span></div>';
          if (!r.devices || r.devices.length === 0) {
            var noneDiv = document.createElement("div");
            noneDiv.className = "empty-note";
            noneDiv.textContent = "该房间暂无在线可控设备";
            dSec.appendChild(noneDiv);
          } else {
            var wrap = document.createElement("div");
            wrap.className = "grid-wrap";
            var j;
            for (j = 0; j < r.devices.length; j++) {
              var cell = document.createElement("div");
              cell.className = "g2";
              cell.appendChild(HaView.createDevCard(r.devices[j], false));
              wrap.appendChild(cell);
            }
            dSec.appendChild(wrap);
          }
          box.appendChild(dSec);
          return;
        }
      }

      titleEl.textContent = "全屋重要提示";
      subEl.textContent = (State.roomsData.updated_at ? (State.roomsData.updated_at + " · ") : "") + "点击设备卡片可开关";

      var micros = State.roomsData.micro_envs || [];
      if (micros.length > 0) {
        var mSec = document.createElement("div");
        mSec.className = "sec-block";
        mSec.innerHTML = '<div class="sec-title"><span>重点微环境监测</span><span>自动归类</span></div>';
        var mWrap = document.createElement("div");
        mWrap.className = "grid-wrap";
        var mi;
        for (mi = 0; mi < micros.length && mi < 4; mi++) {
          var mc = document.createElement("div");
          mc.className = "g3";
          var mv = micros[mi];
          var tNum = String(mv.temp || "--").replace(/°C$/, "");
          var tUnit = /°C$/.test(mv.temp || "") ? "<small>°C</small>" : "";
          mc.innerHTML = '<div class="env-card"><div class="env-name">' + Util.escHtml(mv.name) +
            '</div><div class="env-val">' + Util.escHtml(tNum) + tUnit +
            '</div><div class="env-sub">' + Util.escHtml(mv.sub || mv.area_name || "") + '</div></div>';
          mWrap.appendChild(mc);
        }
        mSec.appendChild(mWrap);
        box.appendChild(mSec);
      }

      var maintList = State.roomsData.maintenance_items || [];
      var maintSec = document.createElement("div");
      maintSec.className = "sec-block";
      maintSec.innerHTML = '<div class="sec-title"><span>需要维护的设备</span><span>' +
        (maintList.length > 0 ? (maintList.length + " 项待处理") : "状态正常") + '</span></div>';
      if (maintList.length === 0) {
        var maintOk = document.createElement("div");
        maintOk.className = "empty-note ok";
        maintOk.textContent = "全部设备电量与状态正常";
        maintSec.appendChild(maintOk);
      } else {
        var maintWrap = document.createElement("div");
        maintWrap.className = "grid-wrap";
        var mai;
        for (mai = 0; mai < maintList.length; mai++) {
          (function (item) {
            var mCell = document.createElement("div");
            mCell.className = "g2";
            var canJump = !!(item.area_id && item.area_id !== "unassigned" && HaView.findRoom(item.area_id));
            var card = document.createElement(canJump ? "button" : "div");
            if (canJump) card.type = "button";
            card.className = "maint-card " + (item.severity === "crit" ? "crit" : "warn");
            var areaPrefix = (item.area_name && item.area_name !== "未分配") ? (item.area_name + " · ") : "";
            card.innerHTML =
              '<div class="maint-info"><div class="maint-name">' + Util.escHtml(item.name || item.entity_id) + '</div>' +
              '<div class="maint-sub">' + Util.escHtml(areaPrefix + (item.detail || "")) + '</div></div>' +
              '<span class="maint-val">' + Util.escHtml(item.value || "") + '</span>';
            if (canJump) {
              card.onclick = function () { State.activeRoomId = item.area_id; HaView.renderAll(); };
            }
            mCell.appendChild(card);
            maintWrap.appendChild(mCell);
          })(maintList[mai]);
        }
        maintSec.appendChild(maintWrap);
      }
      box.appendChild(maintSec);

      var rooms = State.roomsData.rooms || [];
      var tempRooms = [];
      var ri;
      for (ri = 0; ri < rooms.length; ri++) {
        if (rooms[ri].temp) tempRooms.push(rooms[ri]);
      }
      if (tempRooms.length > 0) {
        var tSec = document.createElement("div");
        tSec.className = "sec-block";
        tSec.innerHTML = '<div class="sec-title"><span>各房间温度速览</span><span>点击直达房间</span></div>';
        var tWrap = document.createElement("div");
        tWrap.className = "grid-wrap";
        for (ri = 0; ri < tempRooms.length; ri++) {
          (function (rm) {
            var tcCell = document.createElement("div");
            tcCell.className = "g3";
            var tc = document.createElement("button");
            tc.type = "button";
            tc.className = "temp-chip";
            tc.innerHTML = '<span class="temp-chip-name">' + Util.escHtml(rm.name) +
              '</span><span class="temp-chip-val">' + Util.escHtml(rm.temp.replace(/C$/, "")) + '</span>';
            tc.onclick = function () { State.activeRoomId = rm.id; HaView.renderAll(); };
            tcCell.appendChild(tc);
            tWrap.appendChild(tcCell);
          })(tempRooms[ri]);
        }
        tSec.appendChild(tWrap);
        box.appendChild(tSec);
      }

      var actives = State.roomsData.active_devices || [];
      var aSec = document.createElement("div");
      aSec.className = "sec-block";
      aSec.innerHTML = '<div class="sec-title"><span>当前开启的重要设备 (' + actives.length + ')</span><span>点击可关闭</span></div>';
      if (actives.length === 0) {
        var okNote = document.createElement("div");
        okNote.className = "empty-note ok";
        okNote.textContent = "全部已暴露设备均已关闭";
        aSec.appendChild(okNote);
      } else {
        var aWrap = document.createElement("div");
        aWrap.className = "grid-wrap";
        var ai;
        for (ai = 0; ai < actives.length; ai++) {
          var ac = document.createElement("div");
          ac.className = "g2";
          ac.appendChild(HaView.createDevCard(actives[ai], true));
          aWrap.appendChild(ac);
        }
        aSec.appendChild(aWrap);
      }
      box.appendChild(aSec);
    },
    renderAll: function () {
      HaView.updateTopSummary();
      CamView.syncFromRooms(State.roomsData ? State.roomsData.cameras : []);
      HaView.renderRoomList();
      HaView.renderCenter();
      AssistView.renderChips(State.activeRoomId === "overview" ? null : HaView.findRoom(State.activeRoomId));
    }
  };

  var AssistView = {
    renderChips: function (roomObj) {
      var box = Util.byId("haRoomChips");
      box.innerHTML = "";
      var list = [];
      var i;
      if (roomObj && roomObj.quick_queries && roomObj.quick_queries.length > 0) {
        for (i = 0; i < roomObj.quick_queries.length && i < 3; i++) {
          list.push({ label: roomObj.quick_queries[i], text: roomObj.quick_queries[i] });
        }
      } else {
        for (i = 0; i < DEFAULT_QUICK.length && i < 3; i++) {
          list.push(DEFAULT_QUICK[i]);
        }
      }
      for (i = 0; i < list.length; i++) {
        (function (item) {
          var cell = document.createElement("div");
          cell.className = "chip-cell";
          var b = document.createElement("button");
          b.type = "button";
          b.className = "chip";
          b.textContent = item.label;
          b.onclick = function () { AssistView.send(item.text); };
          cell.appendChild(b);
          box.appendChild(cell);
        })(list[i]);
      }
    },
    send: function (text) {
      var clean = Util.trim(text);
      if (!clean) return;
      if (clean.indexOf("拍照") !== -1 && State.primaryCamId) {
        CamView.openModal(State.primaryCamId, State.primaryCamName);
      }
      if (window.DeskVoice && typeof window.DeskVoice.askHaText === "function") {
        window.DeskVoice.askHaText(clean);
        return;
      }
      Util.byId("haSend").disabled = true;
      Util.byId("haQaQ").textContent = clean;
      Util.byId("haQaA").textContent = "正在询问 HA Assist…";
      Util.byId("haQaMeta").textContent = "思考中";
      Api.json("POST", "/api/desk/ha/assist", { text: clean, language: "zh-CN" }, 75000, function (err, status, data) {
        Util.byId("haSend").disabled = false;
        if (err || (data && data.ok === false)) {
          var errMsg = err || (data && data.error) || "未知错误";
          Util.byId("haQaA").textContent = "请求失败：" + errMsg;
          Util.byId("haQaMeta").textContent = "失败";
          return;
        }
        Util.byId("haQaQ").textContent = (data && data.query) ? data.query : clean;
        Util.byId("haQaA").textContent = (data && data.reply) ? data.reply : "已完成";
        Util.byId("haQaMeta").textContent = "已回复" + ((data && data.updated_at) ? (" · " + data.updated_at) : "");
        Poll.rooms(true);
      });
    }
  };

  var OrcaView = {
    stateDotCls: function (st) { return st === "waiting" ? "dot warn" : (st === "working" ? "dot busy" : "dot"); },
    statePillCls: function (st) { return st === "waiting" ? "pill warn" : (st === "working" ? "pill info" : "pill ok"); },
    findConvInList: function (id) {
      var i;
      for (i = 0; i < State.orcaConvs.length; i++) {
        if (State.orcaConvs[i].id === id) return State.orcaConvs[i];
      }
      return null;
    },
    findConv: function (id) {
      var found = OrcaView.findConvInList(id);
      if (found) return found;
      if (State.activeConvMeta && State.activeConvMeta.id === id) return State.activeConvMeta;
      return null;
    },
    extraBranch: function (raw) {
      var b = Util.trim(raw || "");
      var low = b.toLowerCase();
      return (b && low !== "main" && low !== "master") ? b : "";
    },
    setPill: function (id, text) {
      var el = Util.byId(id);
      if (!el) return;
      if (text) {
        el.textContent = text;
        el.style.display = "inline-block";
      } else {
        el.style.display = "none";
      }
    },
    isRemoteEnv: function () {
      return !!(State.activeOrcaEnv && State.activeOrcaEnv !== "local");
    },
    envQueryPart: function () {
      return OrcaView.isRemoteEnv() ? ("&env=" + encodeURIComponent(State.activeOrcaEnv)) : "";
    },
    findEnv: function (envId) {
      var list = State.orcaEnvs || [];
      var i;
      for (i = 0; i < list.length; i++) {
        if (list[i].id === envId) return list[i];
      }
      return null;
    },
    envLabel: function (envId) {
      var id = envId || State.activeOrcaEnv || "local";
      var cur = OrcaView.findEnv(id);
      if (cur) return cur.short_label || cur.name || cur.id;
      if (id === "local") return "本机";
      return (id === State.activeOrcaEnv && State.activeOrcaEnvLabel) ? State.activeOrcaEnvLabel : id;
    },
    renderEnvBar: function () {
      var wrap = Util.byId("orcaEnvBar");
      if (!wrap) return;
      var list = State.orcaEnvs || [];
      if (!ORCA_ENABLED || list.length <= 1) {
        wrap.style.display = "none";
        wrap.innerHTML = "";
        return;
      }
      wrap.style.display = "";
      wrap.innerHTML = "";
      var activeEnv = State.activeOrcaEnv || "local";
      var i;
      for (i = 0; i < list.length; i++) {
        (function (entry) {
          var b = document.createElement("button");
          b.type = "button";
          b.className = "orca-env-btn" + (entry.is_local ? "" : " remote") + (entry.id === activeEnv ? " active" : "");
          b.textContent = entry.short_label || entry.name || entry.id;
          b.title = entry.name || entry.id;
          b.onclick = function () { OrcaView.selectEnv(entry.id); };
          wrap.appendChild(b);
        })(list[i]);
      }
    },
    loadEnvs: function (force) {
      if (!ORCA_ENABLED) return;
      var url = "/api/desk/orca/environments" + (force ? "?refresh=1" : "");
      Api.json("GET", url, null, 8000, function (err, status, data) {
        if (err || !data || !data.ok || !data.environments || !data.environments.length) return;
        State.orcaEnvs = data.environments;
        State.activeOrcaEnvLabel = OrcaView.envLabel();
        OrcaView.renderEnvBar();
        OrcaView.renderHeader();
      });
    },
    selectEnv: function (envId) {
      var nextEnv = envId || "local";
      var curEnv = State.activeOrcaEnv || "local";
      if (nextEnv === curEnv) return;
      State.orcaEnvGen = (State.orcaEnvGen || 0) + 1;
      State.orcaDetailGen = (State.orcaDetailGen || 0) + 1;
      OrcaView.resetActionArms();
      if (State.drOpen) OrcaView.closeDrModal();
      if (State.hpOpen) OrcaView.closeHelperModal();
      State.activeOrcaEnv = nextEnv;
      State.activeOrcaEnvLabel = OrcaView.envLabel(nextEnv);
      State.orcaConvs = [];
      State.orcaWaitingCount = 0;
      State.orcaWorkingCount = 0;
      State.activeConvId = "";
      State.activeConvMeta = null;
      State.orcaMessages = [];
      State.orcaHasMore = false;
      State.orcaNextBefore = "";
      State.orcaSyncKey = "";
      State.orcaLoadedEarlier = false;
      State.orcaSqliteCtxPct = null;
      State.suggestSyncing = false;
      var vert = Util.byId("orcaConvVertical");
      if (vert) {
        vert.innerHTML = '<div class="empty-note">正在连接 ' + Util.escHtml(State.activeOrcaEnvLabel) + '…</div>';
      }
      var countEl = Util.byId("orcaConvCount");
      if (countEl) countEl.textContent = "0 个";
      var box = Util.byId("orcaTranscript");
      if (box) box.innerHTML = '<div class="empty-note">正在读取会话…</div>';
      OrcaView.renderEnvBar();
      OrcaView.renderHeader();
      OrcaView.renderSuggest(State.lastSuggest);
      Poll.conversations(true);
    },
    isSuggestSynced: function () {
      if (OrcaView.isRemoteEnv()) return false;
      var s = State.lastSuggest;
      if (!s || !s.available || State.suggestSyncing) return false;
      if (s.activeSessionId && State.activeConvId && s.activeSessionId !== State.activeConvId) return false;
      return true;
    },
    getActiveCtxAction: function () {
      if (OrcaView.isSuggestSynced() && State.lastSuggest.contextAction && State.lastSuggest.contextAction.command) {
        return State.lastSuggest.contextAction;
      }
      return { command: "/compact", label: "压缩", confirmLabel: "确认压缩?" };
    },
    getEffectiveCtxPct: function () {
      if (
        OrcaView.isSuggestSynced() &&
        State.lastSuggest.contextPercent !== null &&
        State.lastSuggest.contextPercent !== undefined
      ) {
        return Number(State.lastSuggest.contextPercent);
      }
      if (State.orcaSqliteCtxPct !== null && State.orcaSqliteCtxPct !== undefined) {
        return Number(State.orcaSqliteCtxPct);
      }
      var c = OrcaView.findConv(State.activeConvId);
      if (c && c.context_percent !== null && c.context_percent !== undefined) {
        return Number(c.context_percent);
      }
      return null;
    },
    renderCompactBtn: function () {
      var btn = Util.byId("orcaCompactBtn");
      if (!btn) return;
      var remote = OrcaView.isRemoteEnv();
      if (State.compactBusy) {
        btn.disabled = true;
        btn.textContent = "压缩中…";
        btn.className = "mini-btn compact-btn";
        return;
      }
      btn.disabled = !State.activeConvId || remote;
      var act = OrcaView.getActiveCtxAction();
      var effCtx = OrcaView.getEffectiveCtxPct();
      var highCtx = (effCtx !== null && !isNaN(effCtx) && effCtx >= 65);
      if (State.compactArmed) {
        btn.textContent = act.confirmLabel || "确认压缩?";
        btn.className = "mini-btn compact-btn armed";
      } else {
        btn.textContent = act.label || "压缩";
        btn.className = highCtx ? "mini-btn compact-btn warn" : "mini-btn compact-btn";
      }
      btn.title = remote ? "远端会话暂不支持" : ("两步确认发送 " + (act.command || "/compact") + " 压缩当前会话上下文");
    },
    resetCompactArm: function () {
      State.compactArmed = false;
      if (State.compactArmTimer) {
        clearTimeout(State.compactArmTimer);
        State.compactArmTimer = null;
      }
      OrcaView.renderCompactBtn();
    },
    renderClearBtn: function () {
      var btn = Util.byId("orcaClearBtn");
      if (!btn) return;
      var remote = OrcaView.isRemoteEnv();
      if (State.clearBusy) {
        btn.disabled = true;
        btn.textContent = "清空中…";
        btn.className = "mini-btn clear-btn";
        return;
      }
      btn.disabled = !State.activeConvId || remote;
      btn.title = remote ? "远端会话暂不支持" : "两步确认发送 /clear 清空当前会话上下文";
      if (State.clearArmed) {
        btn.textContent = "确认清空?";
        btn.className = "mini-btn clear-btn armed";
      } else {
        btn.textContent = "清空";
        btn.className = "mini-btn clear-btn";
      }
    },
    resetClearArm: function () {
      State.clearArmed = false;
      if (State.clearArmTimer) {
        clearTimeout(State.clearArmTimer);
        State.clearArmTimer = null;
      }
      OrcaView.renderClearBtn();
    },
    renderSkillBtns: function () {
      var remote = OrcaView.isRemoteEnv();
      var busyAny = !!(State.tidyBusy || State.drBusy || State.hpBusy);
      var hasConv = !!State.activeConvId;
      var tidyBtn = Util.byId("orcaTidyBtn");
      if (tidyBtn) {
        tidyBtn.disabled = (!hasConv || busyAny || remote);
        tidyBtn.title = remote ? "远端会话暂不支持" : "两步确认触发 tidy 轻重整当前改动";
        if (State.tidyBusy) {
          tidyBtn.textContent = "…";
          tidyBtn.className = "mini-btn skill-btn td";
        } else if (State.tidyArmed) {
          tidyBtn.textContent = "确认";
          tidyBtn.className = "mini-btn skill-btn td armed";
        } else {
          tidyBtn.textContent = "TD";
          tidyBtn.className = "mini-btn skill-btn td";
        }
      }
      var drBtn = Util.byId("orcaDrBtn");
      if (drBtn) {
        drBtn.disabled = (!hasConv || busyAny || remote);
        drBtn.title = remote ? "远端会话暂不支持" : "新开独立会话执行 deep-review 深度审查";
        drBtn.textContent = State.drBusy ? "…" : "DR";
      }
      var hpBtn = Util.byId("orcaHelperBtn");
      if (hpBtn) {
        hpBtn.disabled = (!hasConv || busyAny || remote);
        hpBtn.title = remote ? "远端会话暂不支持" : "轻量助手（同步 orca-suggest 快捷指令）";
        hpBtn.textContent = State.hpBusy ? "…" : "LT";
      }
      var suggRefBtn = Util.byId("suggRefreshBtn");
      if (suggRefBtn) {
        suggRefBtn.disabled = remote;
      }
    },
    resetTidyArm: function () {
      State.tidyArmed = false;
      if (State.tidyArmTimer) {
        clearTimeout(State.tidyArmTimer);
        State.tidyArmTimer = null;
      }
      OrcaView.renderSkillBtns();
    },
    resetActionArms: function () {
      OrcaView.resetCompactArm();
      OrcaView.resetClearArm();
      OrcaView.resetTidyArm();
    },
    applyFont: function () {
      var size = ORCA_FONT_STEPS[State.orcaFontIdx] || 12.5;
      var box = Util.byId("orcaTranscript");
      if (box) box.style.fontSize = size + "px";
      var dec = Util.byId("orcaFontDecBtn");
      var inc = Util.byId("orcaFontIncBtn");
      if (dec) {
        dec.disabled = (State.orcaFontIdx <= 0);
        dec.title = "缩小文字（当前 " + size + "px）";
      }
      if (inc) {
        inc.disabled = (State.orcaFontIdx >= ORCA_FONT_STEPS.length - 1);
        inc.title = "放大文字（当前 " + size + "px）";
      }
    },
    renderSuggCollapse: function () {
      var box = Util.byId("suggBox");
      var tBtn = Util.byId("suggToggleBtn");
      var titleEl = Util.byId("suggTitle");
      if (!box || !tBtn || !titleEl) return;
      box.className = State.suggCollapsed ? "sugg-box collapsed" : "sugg-box";
      tBtn.textContent = State.suggCollapsed ? "展开" : "收起";
      tBtn.title = State.suggCollapsed ? "展开下句预测" : "收起下句预测";
      var base = "下句预测";
      if (State.lastSuggest && State.lastSuggest.model && State.lastSuggest.available) {
        base += " · " + State.lastSuggest.model;
      }
      if (State.suggCollapsed) {
        var n = (OrcaView.isSuggestSynced() && State.lastSuggest.suggestions) ? State.lastSuggest.suggestions.length : 0;
        titleEl.textContent = base + (n > 0 ? ("（已收起 · " + n + " 条）") : "（已收起）");
      } else {
        titleEl.textContent = base + "（点击填入，或点直发）";
      }
    },
    renderConvLists: function () {
      var vert = Util.byId("orcaConvVertical");
      vert.innerHTML = "";
      Util.byId("orcaConvCount").textContent = State.orcaConvs.length + " 个";
      var topDot = Util.byId("orcaTopDot");
      if (State.orcaWaitingCount > 0) {
        topDot.className = "dot warn";
        Util.byId("orcaTopSummary").textContent = "Orca " + State.orcaWaitingCount + " 待回复";
      } else if (State.orcaWorkingCount > 0) {
        topDot.className = "dot busy";
        Util.byId("orcaTopSummary").textContent = "Orca " + State.orcaWorkingCount + " 运行中";
      } else {
        topDot.className = "dot";
        Util.byId("orcaTopSummary").textContent = "Orca " + State.orcaConvs.length + " 会话";
      }

      var shown = 0;
      var i;
      for (i = 0; i < State.orcaConvs.length; i++) {
        var c = State.orcaConvs[i];
        if (State.activeConvFilter !== "all" && c.state !== State.activeConvFilter) continue;
        vert.appendChild(OrcaView.buildConvCard(c));
        shown += 1;
      }
      if (shown === 0) {
        vert.innerHTML = '<div class="empty-note">当前筛选无会话</div>';
      }
      HaView.updateTopSummary();
    },
    buildConvCard: function (c) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "orca-conv-card" + (c.id === State.activeConvId ? " active" : "");
      var metaParts = [c.agent];
      if (c.model_label) metaParts.push(c.model_label);
      if (c.effort_label) metaParts.push(c.effort_label);
      metaParts.push(c.state_label);
      var branch = OrcaView.extraBranch(c.branch);
      var branchHtml = branch ? ('<span class="conv-branch">' + Util.escHtml(branch) + '</span>') : "";
      var ctxHtml = "";
      if (c.context_percent !== null && c.context_percent !== undefined) {
        var pctNum = Math.round(Number(c.context_percent));
        if (!isNaN(pctNum)) {
          ctxHtml = '<span class="ctx-chip' + (pctNum >= 85 ? " danger" : (pctNum >= 65 ? " warn" : "")) + '">' + pctNum + '%</span>';
        }
      }
      btn.innerHTML =
        '<div class="conv-top"><span class="conv-repo-wrap"><span class="' + OrcaView.stateDotCls(c.state) + '"></span>' +
        '<span class="conv-repo-name">' + Util.escHtml(c.workspace) + '</span>' + branchHtml + '</span>' +
        '<span class="conv-time">' + Util.escHtml(c.time_label || "") + '</span></div>' +
        '<div class="conv-title">' + Util.escHtml(c.title) + '</div>' +
        '<div class="conv-meta"><span class="conv-meta-l">' + Util.escHtml(metaParts.join(" · ")) + '</span>' + ctxHtml + '</div>' +
        '<div class="conv-snippet">' + Util.escHtml(c.snippet || "") + '</div>';
      btn.onclick = function () { OrcaView.selectConv(c); };
      return btn;
    },
    selectConv: function (c) {
      if (!c || !c.id) return;
      var remote = OrcaView.isRemoteEnv();
      State.activeConvId = c.id;
      State.activeConvMeta = c;
      State.orcaMessages = [];
      State.orcaHasMore = false;
      State.orcaNextBefore = "";
      State.orcaSyncKey = "";
      State.orcaLoadedEarlier = false;
      State.orcaSqliteCtxPct = null;
      State.orcaDetailGen += 1;
      State.suggestSyncing = !remote;
      OrcaView.resetActionArms();
      OrcaView.renderConvLists();
      OrcaView.renderHeader();
      OrcaView.renderSuggest(State.lastSuggest);
      var box = Util.byId("orcaTranscript");
      if (box) box.innerHTML = '<div class="empty-note">正在读取对话…</div>';
      OrcaView.loadDetail(c.id, "initial");
      if (!remote) OrcaView.syncSuggestSession(c.id);
    },
    syncSuggestSession: function (sid) {
      if (!ORCA_ENABLED || !sid) return;
      State.suggestSyncGen += 1;
      var myGen = State.suggestSyncGen;
      State.suggestSyncing = true;
      OrcaView.renderSuggest(State.lastSuggest);
      Api.json("POST", "/api/desk/suggest/select", { orcaSessionId: sid }, 10000, function (err, status, data) {
        if (myGen !== State.suggestSyncGen) return;
        State.suggestSyncing = false;
        if (!err && data && data.state) {
          OrcaView.renderSuggest(data.state);
        } else {
          OrcaView.renderSuggest(State.lastSuggest);
        }
      });
    },
    renderHeader: function () {
      var remote = OrcaView.isRemoteEnv();
      var envLabel = OrcaView.envLabel();
      OrcaView.setPill("threadEnvPill", remote ? ("远端 " + envLabel) : "");
      var replyInp = Util.byId("orcaReplyInput");
      if (replyInp) {
        replyInp.placeholder = remote ? ("回复远端会话（" + envLabel + "）…") : "回复当前 Orca 对话…";
      }
      var c = OrcaView.findConv(State.activeConvId);
      if (!c) {
        Util.byId("threadName").textContent = remote ? ("远端 " + envLabel + " · 暂无会话") : "暂无 Orca 会话";
        Util.byId("threadStatePill").textContent = "待命";
        Util.byId("threadStatePill").className = "pill";
        OrcaView.setPill("threadAgentPill", "");
        OrcaView.setPill("threadModelPill", "");
        OrcaView.setPill("threadEffortPill", "");
        OrcaView.setPill("threadCtxPill", "");
        OrcaView.renderCompactBtn();
        OrcaView.renderClearBtn();
        OrcaView.renderSkillBtns();
        return;
      }
      Util.byId("threadDot").className = OrcaView.stateDotCls(c.state);
      Util.byId("threadName").textContent = c.workspace + " · " + c.title;
      Util.byId("threadStatePill").className = OrcaView.statePillCls(c.state);
      Util.byId("threadStatePill").textContent = c.state_label;

      OrcaView.setPill("threadAgentPill", c.agent || "");
      OrcaView.setPill("threadModelPill", c.model_label ? ("模型 " + c.model_label) : "");
      OrcaView.setPill("threadEffortPill", c.effort_label ? ("深度 " + c.effort_label) : "");

      var effCtx = OrcaView.getEffectiveCtxPct();
      var ctxEl = Util.byId("threadCtxPill");
      if (ctxEl) {
        if (effCtx !== null && !isNaN(effCtx)) {
          var rPct = Math.round(effCtx);
          ctxEl.textContent = "上下文 " + rPct + "%";
          ctxEl.className = rPct >= 85 ? "pill red" : (rPct >= 65 ? "pill warn" : "pill ok");
          ctxEl.style.display = "inline-block";
        } else {
          ctxEl.style.display = "none";
        }
      }
      OrcaView.renderCompactBtn();
      OrcaView.renderClearBtn();
      OrcaView.renderSkillBtns();
    },
    renderMessages: function (aiName) {
      var box = Util.byId("orcaTranscript");
      if (!box) return;
      var msgs = State.orcaMessages || [];
      if (msgs.length === 0) {
        box.innerHTML = '<div class="empty-note">该会话暂无可显示的文本消息</div>';
        return;
      }
      box.innerHTML = "";
      if (State.orcaHasMore && State.orcaNextBefore) {
        var wrap = document.createElement("div");
        wrap.className = "orca-earlier-wrap";
        var eBtn = document.createElement("button");
        eBtn.type = "button";
        eBtn.id = "orcaEarlierBtn";
        eBtn.className = "mini-btn orca-earlier-btn";
        eBtn.textContent = "加载更早消息";
        eBtn.onclick = function () {
          OrcaView.loadDetail(State.activeConvId, "earlier");
        };
        wrap.appendChild(eBtn);
        box.appendChild(wrap);
      }
      var i;
      for (i = 0; i < msgs.length; i++) {
        var m = msgs[i];
        var row = document.createElement("div");
        row.className = "msg-row " + (m.role === "user" ? "user" : "ai");
        var who = (m.role === "user" ? "你" : Util.escHtml(aiName));
        var tHtml = m.time_label ? ('<span class="msg-time">' + Util.escHtml(m.time_label) + '</span>') : "";
        var bodyHtml = m.html ? m.html : Util.renderSimpleMd(m.text);
        row.innerHTML =
          '<div class="msg-who">' + who + tHtml + '</div>' +
          '<div class="msg-bubble">' + bodyHtml + '</div>';
        box.appendChild(row);
      }
    },
    loadDetail: function (sid, mode) {
      if (!ORCA_ENABLED || !sid) return;
      var effMode = mode || "poll";
      var isInitial = (effMode === "initial");
      var isEarlier = (effMode === "earlier");
      var isPoll = (!isInitial && !isEarlier);
      var reqLimit = (isPoll && State.orcaLoadedEarlier)
        ? Math.min(200, Math.max(50, State.orcaMessages.length + 10))
        : 50;
      var url = "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "?limit=" + reqLimit + OrcaView.envQueryPart();
      if (isEarlier && State.orcaNextBefore) {
        url += "&before=" + encodeURIComponent(State.orcaNextBefore);
      } else if (isPoll && State.orcaSyncKey) {
        url += "&if_key=" + encodeURIComponent(State.orcaSyncKey);
      }
      var earlierBtn = isEarlier ? Util.byId("orcaEarlierBtn") : null;
      if (earlierBtn) {
        earlierBtn.disabled = true;
        earlierBtn.textContent = "加载中…";
      }
      var myGen = State.orcaDetailGen;
      var myEnvGen = State.orcaEnvGen || 0;
      Api.json("GET", url, null, 10000, function (err, status, data) {
        if ((State.orcaEnvGen || 0) !== myEnvGen || sid !== State.activeConvId || myGen !== State.orcaDetailGen) return;
        var box = Util.byId("orcaTranscript");
        if (err || !data || !data.ok) {
          if (isInitial) {
            State.orcaSyncKey = "";
            if (box) {
              box.innerHTML = '<div class="empty-note">读取对话失败：' + Util.escHtml(err || (data && data.error) || "离线") + '</div>';
            }
          } else if (isEarlier) {
            var eb = Util.byId("orcaEarlierBtn");
            if (eb) {
              eb.disabled = false;
              eb.textContent = "加载更早消息";
            }
            var stEl = Util.byId("orcaStatusTxt");
            if (stEl) stEl.textContent = "加载更早失败";
          }
          return;
        }
        if (data.unchanged) return;
        if (!isEarlier && data.sync_key !== undefined && data.sync_key !== null) {
          State.orcaSyncKey = String(data.sync_key);
        }
        var c = OrcaView.findConv(sid);
        var ctxChanged = false;
        if (c) {
          if (data.model_label !== undefined) c.model_label = data.model_label;
          if (data.effort_label !== undefined) c.effort_label = data.effort_label;
          if (data.model !== undefined) c.model = data.model;
          if (data.effort !== undefined) c.effort = data.effort;
        }
        if (data.context_percent !== undefined && data.context_percent !== null) {
          State.orcaSqliteCtxPct = data.context_percent;
          if (c) {
            var prevRounded = (c.context_percent !== null && c.context_percent !== undefined)
              ? Math.round(Number(c.context_percent))
              : null;
            var nextRounded = Math.round(Number(data.context_percent));
            c.context_percent = data.context_percent;
            if (prevRounded !== nextRounded) ctxChanged = true;
          }
        }
        if (ctxChanged) OrcaView.renderConvLists();
        OrcaView.renderHeader();

        var aiName = (data.agent || (c ? c.agent : "Agent"));
        var incoming = data.messages || [];
        if (isEarlier) {
          var oldScrollH = box ? box.scrollHeight : 0;
          var oldScrollT = box ? box.scrollTop : 0;
          State.orcaLoadedEarlier = true;
          State.orcaMessages = incoming.concat(State.orcaMessages);
          State.orcaHasMore = !!data.has_more;
          State.orcaNextBefore = data.next_before || "";
          OrcaView.renderMessages(aiName);
          if (box) box.scrollTop = oldScrollT + (box.scrollHeight - oldScrollH);
          var statusEl = Util.byId("orcaStatusTxt");
          if (statusEl) statusEl.textContent = "已加载 " + incoming.length + " 条更早消息";
          return;
        }
        var wasNearBottom = box ? (box.scrollHeight - box.scrollTop - box.clientHeight < 70) : true;
        if (isPoll && State.orcaLoadedEarlier && !wasNearBottom && incoming.length < State.orcaMessages.length) {
          return;
        }
        State.orcaMessages = incoming;
        State.orcaHasMore = !!data.has_more;
        State.orcaNextBefore = data.next_before || "";
        OrcaView.renderMessages(aiName);
        if (box && (isInitial || wasNearBottom)) {
          box.scrollTop = box.scrollHeight;
        }
      });
    },
    renderSuggest: function (data) {
      if (data) {
        State.lastSuggest = data;
        if (data.seq !== undefined) State.suggestSeq = data.seq;
      }
      OrcaView.renderSuggCollapse();

      var listEl = Util.byId("suggList");
      var s = State.lastSuggest;
      listEl.innerHTML = "";
      if (OrcaView.isRemoteEnv()) {
        listEl.innerHTML = '<div class="empty-note" style="padding:6px;">远端会话（' + Util.escHtml(OrcaView.envLabel()) + '）暂不支持 Local Suggest 预测，可直接输入或语音发送</div>';
        OrcaView.renderHeader();
        return;
      }
      if (State.suggestSyncing) {
        listEl.innerHTML = '<div class="empty-note" style="padding:6px;">正在同步该会话预测…</div>';
        OrcaView.renderHeader();
        return;
      }
      if (!s || !s.available) {
        listEl.innerHTML = '<div class="empty-note" style="padding:6px;">' + Util.escHtml((s && s.error) || "Local Suggest 离线") + '</div>';
        OrcaView.renderHeader();
        return;
      }
      var synced = OrcaView.isSuggestSynced();
      if (!synced) {
        listEl.innerHTML = '<div class="empty-note" style="padding:6px;">预测仍属于另一会话，点击左侧会话或右上「重测」同步</div>';
        OrcaView.renderHeader();
        return;
      }
      var items = s.suggestions || [];
      if (items.length === 0) {
        var msg = s.status === "working" ? "AI 正在回复，结束后自动生成预测" : (s.status === "loading" ? "正在生成三条预测…" : "暂无预测，点右上「重测」生成");
        listEl.innerHTML = '<div class="empty-note" style="padding:6px;">' + Util.escHtml(msg) + '</div>';
      } else {
        var i;
        for (i = 0; i < items.length && i < 3; i++) {
          (function (idx, text) {
            var row = document.createElement("div");
            row.className = "sugg-row";
            var fb = document.createElement("button");
            fb.type = "button";
            fb.className = "sugg-fill";
            fb.innerHTML = '<span class="sugg-num">' + (idx + 1) + '</span><span class="sugg-text">' + Util.escHtml(text) + '</span>';
            fb.onclick = function () {
              Util.byId("orcaReplyInput").value = text;
              Util.byId("orcaStatusTxt").textContent = "已填入预测 " + (idx + 1);
            };
            var sb = document.createElement("button");
            sb.type = "button";
            sb.className = "sugg-send";
            sb.textContent = "直发";
            sb.disabled = !synced;
            sb.onclick = function () {
              if (!OrcaView.isSuggestSynced()) return;
              OrcaView.sendReply(text);
            };
            row.appendChild(fb);
            row.appendChild(sb);
            listEl.appendChild(row);
          })(i, items[i]);
        }
      }
      var qp = s.quickPrompts || [];
      if (qp.length > 0) {
        var qRow = Util.byId("orcaQuickRow");
        qRow.innerHTML = "";
        var k;
        for (k = 0; k < qp.length && k < 3; k++) {
          (function (txt) {
            var b = document.createElement("button");
            b.type = "button";
            b.className = "chip";
            b.textContent = txt;
            b.onclick = function () { Util.byId("orcaReplyInput").value = txt; };
            qRow.appendChild(b);
          })(qp[k]);
        }
      }
      OrcaView.renderHeader();
    },
    sendReply: function (text) {
      if (!ORCA_ENABLED) return;
      var clean = Util.trim(text);
      if (!clean) return;
      if (!State.activeConvId) {
        Util.byId("orcaStatusTxt").textContent = "请先选择一个会话";
        return;
      }
      Util.byId("orcaSendBtn").disabled = true;
      Util.byId("orcaStatusTxt").textContent = "正在发送…";
      var sendPayload = { text: clean };
      if (OrcaView.isRemoteEnv()) {
        sendPayload.env = State.activeOrcaEnv;
      }
      Api.json("POST", "/api/desk/orca/conversations/" + encodeURIComponent(State.activeConvId) + "/send", sendPayload, 15000, function (err, status, data) {
        Util.byId("orcaSendBtn").disabled = false;
        if (err || (data && data.ok === false)) {
          Util.byId("orcaStatusTxt").textContent = "发送失败：" + (err || (data && data.error) || "");
          return;
        }
        Util.byId("orcaReplyInput").value = "";
        Util.byId("orcaStatusTxt").textContent = "已发送至会话";
        setTimeout(function () {
          OrcaView.loadDetail(State.activeConvId, "poll");
          Poll.conversations(true);
        }, 600);
      });
    },
    compact: function () {
      if (!ORCA_ENABLED || OrcaView.isRemoteEnv() || State.compactBusy) return;
      if (!State.activeConvId) {
        Util.byId("orcaStatusTxt").textContent = "请先选择一个会话";
        return;
      }
      var act = OrcaView.getActiveCtxAction();
      if (!State.compactArmed) {
        OrcaView.resetActionArms();
        State.compactArmed = true;
        OrcaView.renderCompactBtn();
        Util.byId("orcaStatusTxt").textContent = "再点一次「" + (act.confirmLabel || "确认压缩?") + "」发送压缩指令";
        if (State.compactArmTimer) clearTimeout(State.compactArmTimer);
        State.compactArmTimer = setTimeout(function () {
          State.compactArmed = false;
          State.compactArmTimer = null;
          OrcaView.renderCompactBtn();
        }, 4000);
        return;
      }
      OrcaView.resetCompactArm();
      State.compactBusy = true;
      OrcaView.renderCompactBtn();
      Util.byId("orcaStatusTxt").textContent = "正在压缩上下文…";
      Api.json("POST", "/api/desk/orca/conversations/" + encodeURIComponent(State.activeConvId) + "/compact", {}, 20000, function (err, status, data) {
        State.compactBusy = false;
        OrcaView.renderCompactBtn();
        if (err || (data && data.ok === false)) {
          Util.byId("orcaStatusTxt").textContent = "压缩失败：" + (err || (data && data.error) || "");
          return;
        }
        State.orcaSyncKey = "";
        if (data && data.suggest) OrcaView.renderSuggest(data.suggest);
        Util.byId("orcaStatusTxt").textContent = (data && data.message) ? data.message : "已发送压缩指令";
        setTimeout(function () {
          OrcaView.loadDetail(State.activeConvId, "poll");
          Poll.conversations(true);
          Poll.suggest(true);
        }, 800);
      });
    },
    clearConv: function () {
      if (!ORCA_ENABLED || OrcaView.isRemoteEnv() || State.clearBusy) return;
      if (!State.activeConvId) {
        Util.byId("orcaStatusTxt").textContent = "请先选择一个会话";
        return;
      }
      if (!State.clearArmed) {
        OrcaView.resetActionArms();
        State.clearArmed = true;
        OrcaView.renderClearBtn();
        Util.byId("orcaStatusTxt").textContent = "再点一次「确认清空?」发送 /clear 清空当前会话";
        if (State.clearArmTimer) clearTimeout(State.clearArmTimer);
        State.clearArmTimer = setTimeout(function () {
          State.clearArmed = false;
          State.clearArmTimer = null;
          OrcaView.renderClearBtn();
        }, 4000);
        return;
      }
      OrcaView.resetClearArm();
      State.clearBusy = true;
      OrcaView.renderClearBtn();
      var sid = State.activeConvId;
      Util.byId("orcaStatusTxt").textContent = "正在清空会话…";
      Api.json("POST", "/api/desk/orca/conversations/" + encodeURIComponent(sid) + "/clear", {}, 20000, function (err, status, data) {
        State.clearBusy = false;
        OrcaView.renderClearBtn();
        if (err || (data && data.ok === false)) {
          Util.byId("orcaStatusTxt").textContent = "清空失败：" + (err || (data && data.error) || "");
          return;
        }
        State.orcaSyncKey = "";
        State.orcaLoadedEarlier = false;
        State.orcaNextBefore = "";
        State.orcaHasMore = false;
        if (data && data.suggest) OrcaView.renderSuggest(data.suggest);
        Util.byId("orcaStatusTxt").textContent = (data && data.message) ? data.message : "已发送 /clear 清空指令";
        setTimeout(function () {
          OrcaView.loadDetail(sid, "initial");
          Poll.conversations(true);
          Poll.suggest(true);
        }, 800);
      });
    },
    switchToLaunchedConv: function (targetSid) {
      var found = OrcaView.findConvInList(targetSid);
      if (found) {
        OrcaView.selectConv(found);
        setTimeout(function () { Poll.conversations(true); }, 1500);
        return;
      }
      Poll.conversations(true, targetSid, 2);
    },
    triggerTidy: function () {
      if (!ORCA_ENABLED || OrcaView.isRemoteEnv() || !State.activeConvId || State.tidyBusy || State.drBusy || State.hpBusy) return;
      if (!State.tidyArmed) {
        OrcaView.resetActionArms();
        State.tidyArmed = true;
        OrcaView.renderSkillBtns();
        var st = Util.byId("orcaStatusTxt");
        if (st) st.textContent = "再点一次「确认」触发 tidy 轻重整当前改动（4 秒自动取消）";
        if (State.tidyArmTimer) clearTimeout(State.tidyArmTimer);
        State.tidyArmTimer = setTimeout(function () {
          State.tidyArmed = false;
          State.tidyArmTimer = null;
          OrcaView.renderSkillBtns();
        }, 4000);
        return;
      }
      var sid = State.activeConvId;
      OrcaView.resetTidyArm();
      State.tidyBusy = true;
      OrcaView.renderSkillBtns();
      var statusEl = Util.byId("orcaStatusTxt");
      if (statusEl) statusEl.textContent = "正在触发 tidy 轻重整…";
      Api.json("POST", "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "/tidy", {}, 15000, function (err, status, data) {
        State.tidyBusy = false;
        OrcaView.renderSkillBtns();
        var sEl = Util.byId("orcaStatusTxt");
        if (err || (data && data.ok === false)) {
          if (sEl) sEl.textContent = "触发 tidy 失败：" + (err || (data && data.error) || "");
          return;
        }
        State.orcaSyncKey = "";
        if (sEl) sEl.textContent = (data && data.message) ? data.message : "已触发 tidy 轻重整";
        setTimeout(function () {
          OrcaView.loadDetail(sid, "poll");
          Poll.conversations(true);
        }, 800);
      });
    },
    setSheetErr: function (id, msg) {
      var el = Util.byId(id);
      if (!el) return;
      if (msg) {
        el.textContent = msg;
        el.className = "sheet-err show";
      } else {
        el.textContent = "";
        el.className = "sheet-err";
      }
    },
    syncDrBtns: function () {
      var engWrap = Util.byId("orcaDrEngines");
      if (engWrap) {
        var eBtns = engWrap.querySelectorAll("[data-dr-agent]");
        var i;
        for (i = 0; i < eBtns.length; i++) {
          var ag = eBtns[i].getAttribute("data-dr-agent") || "";
          eBtns[i].className = "sheet-opt" + (ag === State.drAgent ? " on" : "");
        }
      }
      var effWrap = Util.byId("orcaDrEfforts");
      if (effWrap) {
        var fBtns = effWrap.querySelectorAll("[data-dr-effort]");
        var j;
        for (j = 0; j < fBtns.length; j++) {
          var ef = fBtns[j].getAttribute("data-dr-effort") || "";
          fBtns[j].className = "sheet-opt" + (ef === State.drEffort ? " on" : "");
        }
      }
    },
    openDrModal: function () {
      if (!ORCA_ENABLED || OrcaView.isRemoteEnv() || !State.activeConvId || State.drBusy || State.tidyBusy || State.hpBusy) return;
      OrcaView.resetActionArms();
      State.drOpen = true;
      State.drAgent = "";
      State.drEffort = "";
      var c = OrcaView.findConv(State.activeConvId);
      var wsName = (c && c.workspace) ? c.workspace : "当前工作区";
      var curBranch = OrcaView.extraBranch(c && c.branch);
      var wsLabel = curBranch ? (wsName + " (" + curBranch + ")") : wsName;
      var curAgent = (c && c.agent) ? c.agent : "当前";
      var wsEl = Util.byId("orcaDrWsTag");
      if (wsEl) wsEl.textContent = "目标工作区：" + wsLabel;
      var sameBtn = Util.byId("orcaDrSameAgentBtn");
      if (sameBtn) sameBtn.textContent = "同当前 (" + curAgent + ")";
      var scopeEl = Util.byId("orcaDrScopeInput");
      if (scopeEl) scopeEl.value = "";
      OrcaView.setSheetErr("orcaDrErrMsg", "");
      OrcaView.syncDrBtns();
      var modal = Util.byId("orcaDrModal");
      if (modal) modal.className = "overlay sheet-modal show";
    },
    closeDrModal: function () {
      if (State.drBusy) return;
      State.drOpen = false;
      var modal = Util.byId("orcaDrModal");
      if (modal) modal.className = "overlay sheet-modal";
      OrcaView.setSheetErr("orcaDrErrMsg", "");
    },
    launchDr: function () {
      if (!ORCA_ENABLED || !State.activeConvId || State.drBusy) return;
      var sid = State.activeConvId;
      var scopeEl = Util.byId("orcaDrScopeInput");
      var scope = scopeEl ? Util.trim(scopeEl.value) : "";
      var chosen = State.drAgent || "";
      State.drBusy = true;
      OrcaView.renderSkillBtns();
      var goBtn = Util.byId("orcaDrGoBtn");
      var cancelBtn = Util.byId("orcaDrCancelBtn");
      var closeBtn = Util.byId("orcaDrCloseBtn");
      if (goBtn) { goBtn.disabled = true; goBtn.textContent = "启动中…"; }
      if (cancelBtn) cancelBtn.disabled = true;
      if (closeBtn) closeBtn.disabled = true;
      OrcaView.setSheetErr("orcaDrErrMsg", "");
      Api.json("POST", "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "/deep-review", {
        agent: chosen,
        scope: scope,
        effort: State.drEffort || ""
      }, 25000, function (err, status, data) {
        State.drBusy = false;
        if (goBtn) { goBtn.disabled = false; goBtn.textContent = "启动新审查会话"; }
        if (cancelBtn) cancelBtn.disabled = false;
        if (closeBtn) closeBtn.disabled = false;
        OrcaView.renderSkillBtns();
        if (err || !data || !data.ok) {
          OrcaView.setSheetErr("orcaDrErrMsg", "启动失败：" + (err || (data && data.error) || "未知错误"));
          return;
        }
        State.drOpen = false;
        var modal = Util.byId("orcaDrModal");
        if (modal) modal.className = "overlay sheet-modal";
        var stEl = Util.byId("orcaStatusTxt");
        if (data.new_session_id) {
          if (stEl) stEl.textContent = "已启动深度审查会话";
          OrcaView.switchToLaunchedConv(data.new_session_id);
        } else {
          if (stEl) stEl.textContent = "已发起深度审查，请查看左侧列表";
          Poll.conversations(true);
        }
      });
    },
    syncHpControls: function () {
      var inp = Util.byId("orcaHpInput");
      var goBtn = Util.byId("orcaHpGoBtn");
      var autoBtn = Util.byId("orcaHpAutoSwitchBtn");
      if (goBtn) {
        goBtn.disabled = State.hpBusy || !Util.trim(inp ? inp.value : "");
        goBtn.textContent = State.hpBusy ? "派发中…" : "派发到轻量会话";
      }
      if (autoBtn) {
        autoBtn.className = State.hpAutoSwitch ? "sheet-chk-btn" : "sheet-chk-btn off";
        autoBtn.textContent = State.hpAutoSwitch ? "✓ 自动切到轻量会话" : "留在当前主对话";
      }
    },
    renderHpPrompts: function () {
      var wrap = Util.byId("orcaHpPrompts");
      if (!wrap) return;
      var list = State.hpPrompts || [];
      var parts = [];
      var k;
      for (k = 0; k < list.length; k++) {
        parts.push(
          '<button type="button" class="sheet-opt' + (k === State.hpPickedIdx ? " on" : "") + '" data-hp-idx="' + k + '">' +
            Util.escHtml(list[k]) +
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
          var inp = Util.byId("orcaHpInput");
          if (inp) inp.value = State.hpPrompts[idx];
          OrcaView.setSheetErr("orcaHpErrMsg", "");
          OrcaView.renderHpPrompts();
          OrcaView.syncHpControls();
        };
      }
    },
    openHelperModal: function () {
      if (!ORCA_ENABLED || OrcaView.isRemoteEnv() || !State.activeConvId || State.hpBusy || State.drBusy || State.tidyBusy) return;
      var sid = State.activeConvId;
      OrcaView.resetActionArms();
      State.hpOpen = true;
      State.hpLoadGen += 1;
      var myGen = State.hpLoadGen;
      var c = OrcaView.findConv(sid);
      var wsName = (c && c.workspace) ? c.workspace : "当前工作区";
      var wsEl = Util.byId("orcaHpWsTag");
      if (wsEl) wsEl.textContent = "工作区：" + wsName;
      var modelEl = Util.byId("orcaHpModelTag");
      if (modelEl) modelEl.textContent = "模型：同步中…";
      var routeEl = Util.byId("orcaHpRouteTag");
      if (routeEl) routeEl.style.display = "none";
      State.hpPrompts = ["检查改动并 commit", "推送当前分支 (push)"];
      State.hpPickedIdx = -1;
      var inp = Util.byId("orcaHpInput");
      if (inp) inp.value = "";
      OrcaView.setSheetErr("orcaHpErrMsg", "");
      OrcaView.renderHpPrompts();
      OrcaView.syncHpControls();
      var modal = Util.byId("orcaHpModal");
      if (modal) modal.className = "overlay sheet-modal show";

      Api.json("GET", "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "/helper", null, 10000, function (err, status, data) {
        if (myGen !== State.hpLoadGen || !State.hpOpen || sid !== State.activeConvId) return;
        if (err || !data || !data.ok) {
          if (modelEl) modelEl.textContent = "模型：默认轻量引擎";
          OrcaView.setSheetErr("orcaHpErrMsg", "同步 orca-suggest 配置失败，仍可直接输入发送");
          return;
        }
        if (data.workspace && wsEl) wsEl.textContent = "工作区：" + data.workspace;
        if (modelEl) modelEl.textContent = "模型：" + (data.model_label || "默认轻量引擎");
        if (routeEl && data.route_label) {
          routeEl.textContent = "通道：" + data.route_label;
          var isIso = (data.route_mode === "isolated_launch");
          routeEl.className = "sheet-chip " + (isIso ? "route-iso" : "route-sync");
          routeEl.style.display = "inline-block";
        }
        if (data.quick_prompts && data.quick_prompts.length) {
          State.hpPrompts = data.quick_prompts;
          if (inp && !Util.trim(inp.value)) {
            State.hpPickedIdx = 0;
            inp.value = data.quick_prompts[0];
          }
          OrcaView.renderHpPrompts();
          OrcaView.syncHpControls();
        }
      });
    },
    closeHelperModal: function () {
      if (State.hpBusy) return;
      State.hpOpen = false;
      State.hpLoadGen += 1;
      var modal = Util.byId("orcaHpModal");
      if (modal) modal.className = "overlay sheet-modal";
      OrcaView.setSheetErr("orcaHpErrMsg", "");
    },
    dispatchHelper: function () {
      if (!ORCA_ENABLED || !State.activeConvId || State.hpBusy) return;
      var inp = Util.byId("orcaHpInput");
      var text = inp ? Util.trim(inp.value) : "";
      if (!text) return;
      var sid = State.activeConvId;
      State.hpBusy = true;
      OrcaView.renderSkillBtns();
      var cancelBtn = Util.byId("orcaHpCancelBtn");
      var closeBtn = Util.byId("orcaHpCloseBtn");
      if (cancelBtn) cancelBtn.disabled = true;
      if (closeBtn) closeBtn.disabled = true;
      OrcaView.setSheetErr("orcaHpErrMsg", "");
      OrcaView.syncHpControls();

      Api.json("POST", "/api/desk/ipad2/conversations/" + encodeURIComponent(sid) + "/helper", {
        text: text
      }, 30000, function (err, status, data) {
        State.hpBusy = false;
        if (cancelBtn) cancelBtn.disabled = false;
        if (closeBtn) closeBtn.disabled = false;
        OrcaView.renderSkillBtns();
        OrcaView.syncHpControls();
        if (err || !data || !data.ok) {
          OrcaView.setSheetErr("orcaHpErrMsg", "派发失败：" + (err || (data && data.error) || "未知错误"));
          return;
        }
        State.hpOpen = false;
        State.hpLoadGen += 1;
        var modal = Util.byId("orcaHpModal");
        if (modal) modal.className = "overlay sheet-modal";
        var msg = data.message || "已派发到轻量会话";
        var stEl = Util.byId("orcaStatusTxt");
        if (stEl) stEl.textContent = msg;
        if (State.hpAutoSwitch && data.session_id) {
          if (data.session_id !== sid) {
            OrcaView.switchToLaunchedConv(data.session_id);
          } else {
            State.orcaSyncKey = "";
            setTimeout(function () {
              OrcaView.loadDetail(sid, "poll");
              Poll.conversations(true);
            }, 800);
          }
        } else {
          setTimeout(function () { Poll.conversations(true); }, 1500);
        }
      });
    }
  };

  var Poll = {
    isPaused: function () {
      return !!(State.dimmed || document.hidden);
    },
    rooms: function (force) {
      State.lastRoomsPollAt = Date.now();
      var url = force ? "/api/desk/rooms?refresh=1" : ("/api/desk/rooms?since=" + State.roomsSeq);
      Api.json("GET", url, null, 10000, function (err, status, data) {
        if (err || status === 304 || !data) return;
        State.roomsData = data;
        if (data.seq !== undefined) State.roomsSeq = data.seq;
        HaView.renderAll();
      });
    },
    conversations: function (force, switchToSid, retryLeft) {
      if (!ORCA_ENABLED) return;
      State.lastOrcaListPollAt = Date.now();
      var myEnvGen = State.orcaEnvGen || 0;
      var isRemote = OrcaView.isRemoteEnv();
      var url = "/api/desk/orca/conversations?limit=20" + OrcaView.envQueryPart() + (force ? "&refresh=1" : "");
      Api.json("GET", url, null, 10000, function (err, status, data) {
        if ((State.orcaEnvGen || 0) !== myEnvGen) return;
        if (err || !data || !data.ok) {
          if (isRemote && !State.orcaConvs.length) {
            var errMsg = "连接 " + OrcaView.envLabel() + " 失败：" + (err || (data && data.error) || "离线");
            var vert = Util.byId("orcaConvVertical");
            if (vert) vert.innerHTML = '<div class="empty-note">' + Util.escHtml(errMsg) + '</div>';
            var box = Util.byId("orcaTranscript");
            if (box) box.innerHTML = '<div class="empty-note">' + Util.escHtml(errMsg) + '</div>';
          }
          return;
        }
        State.orcaConvs = data.conversations || [];
        State.orcaWaitingCount = data.waiting_count || 0;
        State.orcaWorkingCount = data.working_count || 0;
        if (switchToSid) {
          var target = OrcaView.findConvInList(switchToSid);
          if (target) {
            OrcaView.selectConv(target);
            return;
          }
          if (retryLeft > 0) {
            setTimeout(function () {
              Poll.conversations(true, switchToSid, retryLeft - 1);
            }, 1200);
          }
        }
        var i;
        var pickedDefault = false;
        if (!State.activeConvId && State.orcaConvs.length > 0) {
          pickedDefault = true;
          State.activeConvId = State.orcaConvs[0].id;
          State.activeConvMeta = State.orcaConvs[0];
          if (State.activeMode === "orca" && !isRemote) {
            OrcaView.syncSuggestSession(State.activeConvId);
          }
        } else {
          for (i = 0; i < State.orcaConvs.length; i++) {
            if (State.orcaConvs[i].id === State.activeConvId) {
              State.activeConvMeta = State.orcaConvs[i];
              break;
            }
          }
        }
        OrcaView.renderConvLists();
        OrcaView.renderHeader();
        if (State.activeConvId && State.activeMode === "orca") {
          State.lastOrcaDetailPollAt = Date.now();
          OrcaView.loadDetail(State.activeConvId, pickedDefault ? "initial" : "poll");
        }
      });
    },
    suggest: function (force) {
      if (!ORCA_ENABLED || OrcaView.isRemoteEnv()) return;
      var url = force ? "/api/desk/suggest/state?refresh=1" : ("/api/desk/suggest/state?since=" + State.suggestSeq);
      Api.json("GET", url, null, 8000, function (err, status, data) {
        if (err || status === 304 || !data) return;
        if (State.suggestSyncing) return;
        OrcaView.renderSuggest(data);
      });
    },
    tick: function () {
      if (Poll.isPaused()) return;
      var now = Date.now();
      if ((now - State.lastRoomsPollAt) >= 10000) {
        Poll.rooms(false);
      }
      if (!ORCA_ENABLED) return;
      if (State.activeMode === "orca") {
        if ((now - State.lastOrcaListPollAt) >= 5000) {
          Poll.conversations(false);
          Poll.suggest(false);
        }
      } else {
        if (!OrcaView.isRemoteEnv() && (now - State.lastOrcaListPollAt) >= 20000) {
          Poll.conversations(false);
        }
      }
    },
    wake: function () {
      if (Poll.isPaused()) return;
      Poll.rooms(false);
      if (ORCA_ENABLED) {
        if (State.activeMode === "orca" || !OrcaView.isRemoteEnv()) {
          Poll.conversations(false);
        }
        if (State.activeMode === "orca") {
          Poll.suggest(false);
        }
      }
    }
  };

  var App = {
    updateClock: function () {
      var d = new Date();
      var txt = Util.pad2(d.getHours()) + ":" + Util.pad2(d.getMinutes());
      Util.byId("topClock").textContent = txt;
      Util.byId("dimClock").textContent = txt;
    },
    setMode: function (mode) {
      if (!ORCA_ENABLED) mode = "ha";
      if (mode !== "ha" && mode !== "orca") mode = "ha";
      State.activeMode = mode;
      try { window.localStorage.setItem(MODE_KEY, mode); } catch (e) {}
      Util.byId("viewHa").className = (mode === "ha") ? "view-pane active" : "view-pane";
      Util.byId("viewOrca").className = (mode === "orca") ? "view-pane active" : "view-pane";
      Util.byId("modeHaBtn").className = (mode === "ha") ? "seg-btn active" : "seg-btn";
      Util.byId("modeOrcaBtn").className = (mode === "orca") ? "seg-btn active" : "seg-btn";
      if (ORCA_ENABLED && mode === "orca") {
        Poll.conversations(false);
        Poll.suggest(false);
      }
    },
    bindEvents: function () {
      Util.byId("modeHaBtn").onclick = function () { App.setMode("ha"); };
      Util.byId("modeOrcaBtn").onclick = function () { App.setMode("orca"); };

      Util.byId("fullscreenBtn").onclick = function () {
        var doc = document;
        var fsEl = doc.fullscreenElement || doc.webkitFullscreenElement;
        if (Util.canRequestFs()) {
          try {
            if (fsEl) {
              var exitFn = doc.exitFullscreen || doc.webkitExitFullscreen;
              if (exitFn) exitFn.call(doc);
            } else {
              var root = doc.documentElement;
              var reqFn = root.requestFullscreen || root.webkitRequestFullscreen;
              if (reqFn) reqFn.call(root);
            }
            return;
          } catch (e) {}
        }
        Util.byId("a2hsUrl").textContent = window.location.href;
        Util.byId("a2hsModal").className = "overlay a2hs-modal show";
      };
      Util.byId("a2hsCloseBtn").onclick = function () {
        Util.byId("a2hsModal").className = "overlay a2hs-modal";
      };
      Util.byId("a2hsModal").onclick = function (e) {
        var target = (e && e.target) ? e.target : null;
        if (target === Util.byId("a2hsModal")) Util.byId("a2hsModal").className = "overlay a2hs-modal";
      };

      Util.byId("dimBtn").onclick = function () {
        App.updateClock();
        CamView.closeModal();
        if (window.DeskVoice && typeof window.DeskVoice.stopAll === "function") {
          window.DeskVoice.stopAll();
        }
        State.dimmed = true;
        Util.byId("dimOverlay").className = "overlay dim-modal show";
      };
      Util.byId("dimOverlay").onclick = function () {
        State.dimmed = false;
        Util.byId("dimOverlay").className = "overlay dim-modal";
        Poll.wake();
      };

      Util.byId("rightCamSnapBtn").onclick = function () { CamView.refreshInline(State.primaryCamId); };
      Util.byId("openCamRightBtn").onclick = function () { CamView.openModal(State.primaryCamId, State.primaryCamName); };
      Util.byId("camRefreshBtn").onclick = function () {
        var eid = State.modalCamId || State.primaryCamId;
        CamView.openModal(eid, State.modalCamName || State.primaryCamName);
      };
      Util.byId("camCloseBtn").onclick = CamView.closeModal;
      Util.byId("camStage").onclick = function (e) {
        var target = (e && e.target) ? e.target : null;
        if (target === Util.byId("camStage")) CamView.closeModal();
      };

      Util.byId("refreshBtn").onclick = function () {
        Poll.rooms(true);
        if (ORCA_ENABLED) {
          OrcaView.loadEnvs(true);
          Poll.conversations(true);
          Poll.suggest(true);
        }
      };

      Util.byId("haSend").onclick = function () {
        var inp = Util.byId("haInput");
        var val = inp.value;
        inp.value = "";
        AssistView.send(val);
      };
      Util.byId("haInput").onkeydown = function (e) {
        var ev = e || window.event;
        if (ev.keyCode === 13) {
          var val = this.value;
          this.value = "";
          AssistView.send(val);
        }
      };

      var filterBtns = document.querySelectorAll("[data-filter]");
      var fi;
      for (fi = 0; fi < filterBtns.length; fi++) {
        filterBtns[fi].onclick = function () {
          State.activeConvFilter = this.getAttribute("data-filter");
          var k;
          for (k = 0; k < filterBtns.length; k++) {
            filterBtns[k].className = (filterBtns[k] === this) ? "orca-filter-btn active" : "orca-filter-btn";
          }
          OrcaView.renderConvLists();
        };
      }

      var qBtns = document.querySelectorAll("[data-orca-q]");
      var qi;
      for (qi = 0; qi < qBtns.length; qi++) {
        qBtns[qi].onclick = function () {
          Util.byId("orcaReplyInput").value = this.getAttribute("data-orca-q") || "";
        };
      }

      Util.byId("orcaCompactBtn").onclick = OrcaView.compact;
      Util.byId("orcaClearBtn").onclick = OrcaView.clearConv;
      Util.byId("orcaTidyBtn").onclick = OrcaView.triggerTidy;
      Util.byId("orcaDrBtn").onclick = OrcaView.openDrModal;
      Util.byId("orcaHelperBtn").onclick = OrcaView.openHelperModal;

      Util.byId("orcaDrCloseBtn").onclick = OrcaView.closeDrModal;
      Util.byId("orcaDrCancelBtn").onclick = OrcaView.closeDrModal;
      Util.byId("orcaDrGoBtn").onclick = OrcaView.launchDr;
      Util.byId("orcaDrModal").onclick = function (e) {
        var target = (e && e.target) ? e.target : null;
        if (target === Util.byId("orcaDrModal")) OrcaView.closeDrModal();
      };
      var drAgentBtns = document.querySelectorAll("[data-dr-agent]");
      var dai;
      for (dai = 0; dai < drAgentBtns.length; dai++) {
        drAgentBtns[dai].onclick = function () {
          State.drAgent = this.getAttribute("data-dr-agent") || "";
          OrcaView.syncDrBtns();
        };
      }
      var drEffortBtns = document.querySelectorAll("[data-dr-effort]");
      var dei;
      for (dei = 0; dei < drEffortBtns.length; dei++) {
        drEffortBtns[dei].onclick = function () {
          State.drEffort = this.getAttribute("data-dr-effort") || "";
          OrcaView.syncDrBtns();
        };
      }
      Util.byId("orcaDrScopeInput").onkeydown = function (e) {
        var ev = e || window.event;
        if (ev.keyCode === 13) OrcaView.launchDr();
      };

      Util.byId("orcaHpCloseBtn").onclick = OrcaView.closeHelperModal;
      Util.byId("orcaHpCancelBtn").onclick = OrcaView.closeHelperModal;
      Util.byId("orcaHpGoBtn").onclick = OrcaView.dispatchHelper;
      Util.byId("orcaHpModal").onclick = function (e) {
        var target = (e && e.target) ? e.target : null;
        if (target === Util.byId("orcaHpModal")) OrcaView.closeHelperModal();
      };
      Util.byId("orcaHpAutoSwitchBtn").onclick = function () {
        State.hpAutoSwitch = !State.hpAutoSwitch;
        OrcaView.syncHpControls();
      };
      Util.byId("orcaHpInput").oninput = function () {
        State.hpPickedIdx = -1;
        OrcaView.renderHpPrompts();
        OrcaView.syncHpControls();
      };
      Util.byId("orcaHpInput").onkeydown = function (e) {
        var ev = e || window.event;
        if (ev.keyCode === 13) OrcaView.dispatchHelper();
      };
      Util.byId("suggToggleBtn").onclick = function () {
        State.suggCollapsed = !State.suggCollapsed;
        try { window.localStorage.setItem(SUGG_COLLAPSE_KEY, State.suggCollapsed ? "1" : "0"); } catch (e) {}
        OrcaView.renderSuggCollapse();
      };
      Util.byId("suggTitle").onclick = function () {
        if (!State.suggCollapsed) return;
        State.suggCollapsed = false;
        try { window.localStorage.setItem(SUGG_COLLAPSE_KEY, "0"); } catch (e) {}
        OrcaView.renderSuggCollapse();
      };
      Util.byId("orcaFontDecBtn").onclick = function () {
        if (State.orcaFontIdx <= 0) return;
        State.orcaFontIdx -= 1;
        try { window.localStorage.setItem(ORCA_FONT_KEY, String(State.orcaFontIdx)); } catch (e) {}
        OrcaView.applyFont();
      };
      Util.byId("orcaFontIncBtn").onclick = function () {
        if (State.orcaFontIdx >= ORCA_FONT_STEPS.length - 1) return;
        State.orcaFontIdx += 1;
        try { window.localStorage.setItem(ORCA_FONT_KEY, String(State.orcaFontIdx)); } catch (e) {}
        OrcaView.applyFont();
      };
      Util.byId("suggRefreshBtn").onclick = function () {
        if (!ORCA_ENABLED) return;
        var btn = Util.byId("suggRefreshBtn");
        btn.disabled = true;
        btn.textContent = "生成中";
        Api.json("POST", "/api/desk/suggest/refresh", {}, 25000, function (err, status, data) {
          btn.disabled = false;
          btn.textContent = "重测";
          if (!err && data && data.state) OrcaView.renderSuggest(data.state);
        });
      };
      Util.byId("orcaSendBtn").onclick = function () {
        OrcaView.sendReply(Util.byId("orcaReplyInput").value);
      };
      Util.byId("orcaReplyInput").onkeydown = function (e) {
        var ev = e || window.event;
        if (ev.keyCode === 13) OrcaView.sendReply(this.value);
      };

      if (document.addEventListener) {
        document.addEventListener("visibilitychange", function () {
          if (!document.hidden) Poll.wake();
        });
      }
    },
    init: function () {
      if (Util.isStandalone()) {
        Util.byId("fullscreenBtn").style.display = "none";
      }
      App.bindEvents();
      if (window.DeskVoice && typeof window.DeskVoice.init === "function") {
        window.DeskVoice.init({
          onHaCompleted: function () { Poll.rooms(true); },
          onOrcaTranscript: function (txt) {
            var inp = Util.byId("orcaReplyInput");
            if (!inp) return;
            var cur = Util.trim(inp.value);
            inp.value = cur ? (cur + " " + txt) : txt;
          }
        });
      }
      OrcaView.applyFont();
      OrcaView.renderSuggCollapse();
      OrcaView.renderCompactBtn();
      OrcaView.renderClearBtn();
      OrcaView.renderSkillBtns();
      AssistView.renderChips(null);
      App.setMode(State.activeMode);
      App.updateClock();
      setInterval(App.updateClock, 15000);
      Poll.rooms(false);
      if (ORCA_ENABLED) {
        OrcaView.loadEnvs(false);
        Poll.conversations(false);
        if (State.activeMode === "orca") {
          Poll.suggest(false);
        }
      }
      setInterval(Poll.tick, 1000);
    }
  };

  App.init();
})();
