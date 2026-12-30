/* Strict ES5 voice client for /desk (iPad mini 2, iOS 12.5.8 Safari).
 * Pure Web Audio API (no media element, no silent unlock, no polling loop).
 */
(function () {
  var CFG = window.__DESK_CONFIG__ || {};
  var XIAOAI_ENABLED = !!CFG.xiaoaiEnabled;
  var XIAOAI_LABEL = trimStr(CFG.xiaoaiLabel) || "小爱Pro";
  var PLAYBACK_KEY = "desk-voice-playback";
  var MIC_KEY = "desk-voice-mic";
  var PLAYBACK_ORDER = XIAOAI_ENABLED ? ["ipad", "mac", "xiaoai", "off"] : ["ipad", "mac", "off"];
  var PLAYBACK_LABELS = {
    ipad: "播报: iPad",
    mac: "播报: Mac",
    xiaoai: "播报: " + XIAOAI_LABEL,
    off: "播报: 静音"
  };
  var MIC_LABELS = {
    ipad: "话筒: iPad",
    mac: "话筒: Mac"
  };
  var MAX_RECORD_MS = 20000;
  var VAD_SILENCE_MS = 1800;
  var VAD_RMS_THRESHOLD = 0.015;
  var VAD_PEAK_THRESHOLD = 0.04;
  var MIN_CAPTURE_SEC = 0.25;
  var MIN_CAPTURE_PEAK = 0.002;
  var TARGET_SAMPLE_RATE = 16000;

  var hooks = {
    onHaCompleted: null,
    onOrcaTranscript: null
  };

  var phase = "idle"; // idle | starting_mic | recording | processing | playing
  var activeTarget = ""; // "" | "ha" | "orca"
  var activeMicSource = ""; // "" | "ipad" | "mac"
  var opGen = 0;

  var playbackMode = "ipad";
  var micMode = "mac";

  var recCtx = null;
  var recStream = null;
  var recSource = null;
  var recProc = null;
  var recGain = null;
  var recChunks = [];
  var recChunkCount = 0;
  var recTotalSamples = 0;
  var recSampleRate = 44100;
  var recMaxPeak = 0;
  var recLastLevel = 0;
  var recStartedAt = 0;
  var recSpeechDetected = false;
  var recLastVoiceAt = 0;
  var recTimer = null;

  var playCtx = null;
  var playSource = null;
  var playXhr = null;
  var playWatchdog = null;
  var uploadXhr = null;
  var macPlayingActive = false;
  var xiaoaiPlayingActive = false;
  var xiaoaiPlayTimer = null;
  var xiaoaiUseTts = false;
  var xiaoaiTtsLoaded = false;
  var xiaoaiTtsBusy = false;
  var macJobId = "";
  var macPollTimer = null;

  var lastHaClipUrl = "";
  var lastHaReply = "";
  var lastHaUpdatedAt = "";

  function byId(id) {
    return document.getElementById(id);
  }

  function trimStr(s) {
    return String(s || "").replace(/^\s+|\s+$/g, "");
  }

  function getAudioCtxCtor() {
    return window.AudioContext || window.webkitAudioContext || null;
  }

  function isSecureOrigin() {
    var loc = window.location;
    if (!loc) return false;
    if (window.isSecureContext === false) return false;
    return loc.protocol === "https:" || loc.hostname === "localhost" || loc.hostname === "127.0.0.1";
  }

  function canUseIpadMic() {
    return (
      isSecureOrigin() &&
      !!getAudioCtxCtor() &&
      !!(window.navigator && window.navigator.mediaDevices && typeof window.navigator.mediaDevices.getUserMedia === "function")
    );
  }

  function loadPrefs() {
    try {
      var savedPb = window.localStorage.getItem(PLAYBACK_KEY);
      if (savedPb === "ipad" || savedPb === "mac" || savedPb === "off" || (savedPb === "xiaoai" && XIAOAI_ENABLED)) {
        playbackMode = savedPb;
      }
    } catch (e1) {}
    micMode = canUseIpadMic() ? "ipad" : "mac";
    try {
      var savedMic = window.localStorage.getItem(MIC_KEY);
      if (savedMic === "mac") {
        micMode = "mac";
      } else if (savedMic === "ipad" && canUseIpadMic()) {
        micMode = "ipad";
      }
    } catch (e2) {}
  }

  function savePref(key, val) {
    try { window.localStorage.setItem(key, val); } catch (e) {}
  }

  function createAudioCtx() {
    var Ctor = getAudioCtxCtor();
    if (!Ctor) return null;
    try {
      return new Ctor();
    } catch (e) {
      return null;
    }
  }

  function closeAudioCtx(ctx) {
    if (!ctx) return;
    try {
      if (typeof ctx.close === "function" && ctx.state !== "closed") {
        ctx.close();
      }
    } catch (e) {}
  }

  function unlockAudioCtxDummy(ctx) {
    if (!ctx) return;
    try {
      if (ctx.state !== "running" && ctx.state !== "closed" && typeof ctx.resume === "function") {
        ctx.resume();
      }
      var buf = ctx.createBuffer(1, 1, ctx.sampleRate || 44100);
      var src = ctx.createBufferSource();
      src.buffer = buf;
      src.connect(ctx.destination);
      if (typeof src.start === "function") {
        src.start(0);
      } else if (typeof src.noteOn === "function") {
        src.noteOn(0);
      }
    } catch (e) {}
  }

  function setBadge(text, cls) {
    var el = byId("haVoiceBadge");
    if (!el) return;
    el.textContent = text;
    el.className = cls ? ("voice-badge " + cls) : "voice-badge";
  }

  function setHaMeta(text) {
    var el = byId("haQaMeta");
    if (el) el.textContent = text;
  }

  function setOrcaStatus(text) {
    var el = byId("orcaStatusTxt");
    if (el) el.textContent = text;
  }

  function setMicBtnState(btnId, mode, label) {
    var btn = byId(btnId);
    if (!btn) return;
    var span = btn.getElementsByTagName("span")[0];
    if (mode === "recording") {
      btn.className = "btn-mic recording";
      btn.disabled = false;
      if (span) span.textContent = label || "停止";
    } else if (mode === "busy") {
      btn.className = "btn-mic busy";
      btn.disabled = true;
      if (span) span.textContent = label || "处理中";
    } else {
      btn.className = "btn-mic";
      btn.disabled = (mode === "disabled");
      if (span) span.textContent = label || "说话";
    }
  }

  function renderUi() {
    var pbBtn = byId("voicePlaybackBtn");
    if (pbBtn) {
      pbBtn.textContent = PLAYBACK_LABELS[playbackMode] || "播报: iPad";
      pbBtn.className = (playbackMode === "off") ? "tbtn voice-mode-btn muted" : "tbtn voice-mode-btn";
      pbBtn.title = XIAOAI_ENABLED
        ? ("切换播报出口（iPad / Mac / " + XIAOAI_LABEL + " / 静音）")
        : "切换播报出口（iPad / Mac / 静音）";
    }
    var ttsBtn = byId("xiaoaiTtsBtn");
    if (ttsBtn) {
      var showTtsBtn = XIAOAI_ENABLED && playbackMode === "xiaoai";
      ttsBtn.style.display = showTtsBtn ? "inline-block" : "none";
      ttsBtn.disabled = xiaoaiTtsBusy;
      if (xiaoaiTtsBusy) {
        ttsBtn.textContent = "切换中…";
      } else if (!xiaoaiTtsLoaded) {
        ttsBtn.textContent = "声线: --";
      } else {
        ttsBtn.textContent = xiaoaiUseTts ? "声线: HA" : "声线: 原声";
      }
      ttsBtn.className = (xiaoaiTtsLoaded && xiaoaiUseTts) ? "voice-tts-btn on" : "voice-tts-btn";
    }
    var micBtn = byId("voiceMicBtn");
    if (micBtn) {
      micBtn.textContent = MIC_LABELS[micMode] || "话筒: iPad";
      micBtn.className = "tbtn voice-mode-btn";
      micBtn.title = canUseIpadMic() ? "切换话筒来源（iPad / Mac）" : "当前为 HTTP 非安全上下文，仅支持 Mac 话筒";
    }

    var replayBtn = byId("haReplayBtn");
    if (replayBtn) {
      var canReplay = (playbackMode === "xiaoai") ? !!lastHaReply : (!!lastHaClipUrl && playbackMode !== "off");
      replayBtn.style.display = canReplay ? "inline-block" : "none";
      replayBtn.disabled = (phase === "starting_mic" || phase === "recording" || phase === "processing");
    }
    var stopBtn = byId("haStopBtn");
    if (stopBtn) {
      stopBtn.style.display = (phase === "playing" || macPlayingActive || xiaoaiPlayingActive) ? "inline-block" : "none";
    }

    var haSend = byId("haSend");
    if (haSend) {
      haSend.disabled = (phase === "starting_mic" || phase === "recording" || phase === "processing");
    }

    if (phase === "starting_mic") {
      setMicBtnState("haMicBtn", activeTarget === "ha" ? "busy" : "disabled", activeTarget === "ha" ? "启动中" : "说话");
      setMicBtnState("orcaMicBtn", activeTarget === "orca" ? "busy" : "disabled", activeTarget === "orca" ? "启动中" : "说话");
      if (activeTarget === "ha") setBadge("开麦中", "busy");
    } else if (phase === "recording") {
      setMicBtnState("haMicBtn", activeTarget === "ha" ? "recording" : "disabled", activeTarget === "ha" ? "停止" : "说话");
      setMicBtnState("orcaMicBtn", activeTarget === "orca" ? "recording" : "disabled", activeTarget === "orca" ? "停止" : "说话");
      if (activeTarget === "ha") setBadge("聆听中", "rec");
    } else if (phase === "processing") {
      setMicBtnState("haMicBtn", activeTarget === "ha" ? "busy" : "disabled", activeTarget === "ha" ? "识别中" : "说话");
      setMicBtnState("orcaMicBtn", activeTarget === "orca" ? "busy" : "disabled", activeTarget === "orca" ? "转写中" : "说话");
      if (activeTarget === "ha") setBadge("处理中", "busy");
    } else if (phase === "playing") {
      setMicBtnState("haMicBtn", "idle", "说话");
      setMicBtnState("orcaMicBtn", "idle", "说话");
      setBadge("播报中", "play");
    } else {
      setMicBtnState("haMicBtn", "idle", "说话");
      setMicBtnState("orcaMicBtn", "idle", "说话");
      if (macPlayingActive) {
        setBadge("Mac 播报", "play");
      } else if (xiaoaiPlayingActive) {
        setBadge(XIAOAI_LABEL + " 播报", "play");
      } else {
        setBadge("待命", "");
      }
    }
  }

  function clearRecTimer() {
    if (recTimer) {
      clearInterval(recTimer);
      recTimer = null;
    }
  }

  function clearMacPollTimer() {
    if (macPollTimer) {
      clearTimeout(macPollTimer);
      macPollTimer = null;
    }
  }

  function clearPlayWatchdog() {
    if (playWatchdog) {
      clearTimeout(playWatchdog);
      playWatchdog = null;
    }
  }

  function clearXiaoaiPlayTimer() {
    if (xiaoaiPlayTimer) {
      clearTimeout(xiaoaiPlayTimer);
      xiaoaiPlayTimer = null;
    }
  }

  function setXiaoaiPlaying(estSec) {
    clearXiaoaiPlayTimer();
    xiaoaiPlayingActive = true;
    var sec = Number(estSec) || 8;
    var ms = Math.max(4000, Math.min(65000, Math.round(sec * 1000)));
    xiaoaiPlayTimer = setTimeout(function () {
      xiaoaiPlayTimer = null;
      xiaoaiPlayingActive = false;
      renderUi();
    }, ms);
  }

  function syncXiaoaiVoiceState() {
    if (!XIAOAI_ENABLED || xiaoaiTtsBusy) return;
    xhrJson("GET", "/api/desk/voice/xiaoai-voice", null, 8000, function (err, status, data) {
      if (err || !data || data.ok === false) return;
      xiaoaiUseTts = !!data.use_tts;
      xiaoaiTtsLoaded = true;
      renderUi();
    });
  }

  function toggleXiaoaiVoice() {
    if (!XIAOAI_ENABLED || xiaoaiTtsBusy) return;
    var nextVal = !xiaoaiUseTts;
    xiaoaiTtsBusy = true;
    renderUi();
    xhrJson("POST", "/api/desk/voice/xiaoai-voice", { use_tts: nextVal }, 10000, function (err, status, data) {
      xiaoaiTtsBusy = false;
      if (err || !data || data.ok === false) {
        var msg = err || (data && data.error) || "切换失败";
        setHaMeta("声线切换失败：" + msg);
        renderUi();
        return;
      }
      xiaoaiUseTts = !!data.use_tts;
      xiaoaiTtsLoaded = true;
      setHaMeta(xiaoaiUseTts ? (XIAOAI_LABEL + " 已切为 HA 自定义声线") : (XIAOAI_LABEL + " 已切为小爱原声"));
      renderUi();
    });
  }

  function releaseRecNodes() {
    clearRecTimer();
    if (recProc) {
      recProc.onaudioprocess = null;
      try { recProc.disconnect(); } catch (e1) {}
      recProc = null;
    }
    if (recSource) {
      try { recSource.disconnect(); } catch (e2) {}
      recSource = null;
    }
    if (recGain) {
      try { recGain.disconnect(); } catch (e3) {}
      recGain = null;
    }
    if (recStream) {
      var tracks = recStream.getTracks ? recStream.getTracks() : [];
      var i;
      for (i = 0; i < tracks.length; i++) {
        try { tracks[i].stop(); } catch (e4) {}
      }
      recStream = null;
    }
  }

  function stopLocalPlayback(keepMeta) {
    clearPlayWatchdog();
    if (playXhr) {
      try { playXhr.abort(); } catch (e1) {}
      playXhr = null;
    }
    if (playSource) {
      playSource.onended = null;
      try { playSource.stop(0); } catch (e2) {}
      try { playSource.disconnect(); } catch (e3) {}
      playSource = null;
    }
    if (playCtx) {
      var oldCtx = playCtx;
      playCtx = null;
      closeAudioCtx(oldCtx);
    }
    if (phase === "playing") {
      phase = "idle";
    }
    if (!keepMeta && lastHaUpdatedAt) {
      setHaMeta("已回复 · " + lastHaUpdatedAt);
    }
  }

  function abortUpload() {
    if (uploadXhr) {
      try { uploadXhr.abort(); } catch (e) {}
      uploadXhr = null;
    }
  }

  function xhrJson(method, url, payload, timeoutMs, cb) {
    var xhr = new XMLHttpRequest();
    xhr.open(method, url, true);
    xhr.timeout = timeoutMs || 15000;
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
    return xhr;
  }

  function stopPlayback(notifyServer) {
    var hadMac = macPlayingActive;
    var hadXiaoai = xiaoaiPlayingActive;
    macPlayingActive = false;
    xiaoaiPlayingActive = false;
    clearXiaoaiPlayTimer();
    stopLocalPlayback(true);
    if (notifyServer) {
      var payload = (hadXiaoai || playbackMode === "xiaoai") ? { playback: "xiaoai" } : {};
      xhrJson("POST", "/api/desk/voice/stop", payload, 8000, function () {});
    }
    if (hadMac || hadXiaoai || phase === "idle") {
      setHaMeta(lastHaUpdatedAt ? ("已停止 · " + lastHaUpdatedAt) : "已停止");
    }
    renderUi();
  }

  function writeAscii(view, offset, str) {
    var i;
    for (i = 0; i < str.length; i++) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  }

  function encodeWav16kMono(chunks, totalSamples, inputRate) {
    var merged = new Float32Array(totalSamples);
    var pos = 0;
    var i;
    for (i = 0; i < chunks.length; i++) {
      merged.set(chunks[i], pos);
      pos += chunks[i].length;
    }

    var srcRate = inputRate || 44100;
    var samples;
    if (Math.abs(srcRate - TARGET_SAMPLE_RATE) < 1) {
      samples = merged;
    } else {
      var ratio = srcRate / TARGET_SAMPLE_RATE;
      var outLen = Math.max(1, Math.round(totalSamples / ratio));
      samples = new Float32Array(outLen);
      var j;
      for (j = 0; j < outLen; j++) {
        var idx = j * ratio;
        var i0 = Math.floor(idx);
        var i1 = i0 + 1;
        if (i1 >= totalSamples) i1 = totalSamples - 1;
        var frac = idx - i0;
        samples[j] = merged[i0] + (merged[i1] - merged[i0]) * frac;
      }
    }

    var dataLen = samples.length * 2;
    var buffer = new ArrayBuffer(44 + dataLen);
    var view = new DataView(buffer);
    writeAscii(view, 0, "RIFF");
    view.setUint32(4, 36 + dataLen, true);
    writeAscii(view, 8, "WAVE");
    writeAscii(view, 12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, TARGET_SAMPLE_RATE, true);
    view.setUint32(28, TARGET_SAMPLE_RATE * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeAscii(view, 36, "data");
    view.setUint32(40, dataLen, true);

    var outOff = 44;
    var k;
    for (k = 0; k < samples.length; k++) {
      var s = samples[k];
      if (s > 1) s = 1;
      else if (s < -1) s = -1;
      var iv = s < 0 ? Math.round(s * 32768) : Math.round(s * 32767);
      view.setInt16(outOff, iv, true);
      outOff += 2;
    }
    return new Blob([new Uint8Array(buffer)], { type: "audio/wav" });
  }

  function showHaQa(q, a, meta) {
    var qEl = byId("haQaQ");
    var aEl = byId("haQaA");
    if (qEl && q !== null && q !== undefined) qEl.textContent = q;
    if (aEl && a !== null && a !== undefined) aEl.textContent = a;
    if (meta !== null && meta !== undefined) setHaMeta(meta);
  }

  function playClipOnIpad(clipUrl, myGen) {
    if (!clipUrl) {
      closeAudioCtx(playCtx);
      playCtx = null;
      phase = "idle";
      renderUi();
      return;
    }
    if (!playCtx) {
      playCtx = createAudioCtx();
    }
    if (!playCtx) {
      phase = "idle";
      setHaMeta("已回复（浏览器不支持音频播放）");
      renderUi();
      return;
    }
    phase = "playing";
    setHaMeta("正在 iPad 播报…");
    renderUi();

    var xhr = new XMLHttpRequest();
    playXhr = xhr;
    xhr.open("GET", clipUrl, true);
    xhr.responseType = "arraybuffer";
    xhr.timeout = 20000;
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) return;
      if (playXhr === xhr) playXhr = null;
      if (myGen !== opGen) return;
      if ((xhr.status || 0) < 200 || (xhr.status || 0) >= 300 || !xhr.response) {
        stopLocalPlayback(true);
        setHaMeta("音频拉取失败（点「重播」重试）");
        renderUi();
        return;
      }
      if (!playCtx) {
        phase = "idle";
        setHaMeta("已回复（点「重播」收听）");
        renderUi();
        return;
      }
      var activeCtx = playCtx;
      try {
        activeCtx.decodeAudioData(
          xhr.response,
          function (audioBuf) {
            if (myGen !== opGen || playCtx !== activeCtx) return;
            try {
              if (activeCtx.state === "suspended" && typeof activeCtx.resume === "function") {
                activeCtx.resume();
              }
              var src = activeCtx.createBufferSource();
              src.buffer = audioBuf;
              src.connect(activeCtx.destination);
              playSource = src;
              src.onended = function () {
                if (myGen !== opGen || playSource !== src) return;
                stopLocalPlayback(false);
                renderUi();
              };
              if (typeof src.start === "function") {
                src.start(0);
              } else if (typeof src.noteOn === "function") {
                src.noteOn(0);
              }
              clearPlayWatchdog();
              playWatchdog = setTimeout(function () {
                playWatchdog = null;
                if (myGen !== opGen || playCtx !== activeCtx) return;
                if (activeCtx.state === "suspended") {
                  stopLocalPlayback(true);
                  setHaMeta("已回复（点「重播」收听）");
                  renderUi();
                }
              }, 350);
            } catch (playErr) {
              stopLocalPlayback(true);
              setHaMeta("已回复（点「重播」收听）");
              renderUi();
            }
          },
          function () {
            if (myGen !== opGen) return;
            stopLocalPlayback(true);
            setHaMeta("音频解码失败（点「重播」重试）");
            renderUi();
          }
        );
      } catch (decErr) {
        stopLocalPlayback(true);
        setHaMeta("音频解码失败（点「重播」重试）");
        renderUi();
      }
    };
    xhr.ontimeout = function () {
      if (playXhr === xhr) playXhr = null;
      if (myGen !== opGen) return;
      stopLocalPlayback(true);
      setHaMeta("音频下载超时（点「重播」重试）");
      renderUi();
    };
    xhr.onerror = function () {
      if (playXhr === xhr) playXhr = null;
      if (myGen !== opGen) return;
      stopLocalPlayback(true);
      setHaMeta("音频下载失败（点「重播」重试）");
      renderUi();
    };
    xhr.send(null);
  }

  function handleHaResult(data, myGen, fromText) {
    if (myGen !== opGen) return;
    if (!data || data.ok === false) {
      closeAudioCtx(playCtx);
      playCtx = null;
      phase = "idle";
      var errMsg = (data && data.error) ? data.error : "请求失败";
      if (fromText) {
        showHaQa(null, "请求失败：" + errMsg, "失败");
      } else {
        setHaMeta("语音失败：" + errMsg);
        if (data && data.stt_text) {
          showHaQa(data.stt_text, "请求失败：" + errMsg, "失败");
        }
      }
      renderUi();
      return;
    }

    var qTxt = data.query || data.stt_text || "";
    var rTxt = data.reply || "已完成";
    lastHaReply = rTxt;
    lastHaUpdatedAt = data.updated_at || "";
    lastHaClipUrl = data.clip_url || "";

    if (data.xiaoai_mode === "ha_tts" || data.xiaoai_mode === "native") {
      xiaoaiUseTts = (data.xiaoai_mode === "ha_tts");
      xiaoaiTtsLoaded = true;
    }

    var metaTxt = "已回复" + (lastHaUpdatedAt ? (" · " + lastHaUpdatedAt) : "");
    if (data.tts_error) {
      metaTxt = "已回复（TTS 异常：" + data.tts_error + "）";
    }
    if (playbackMode === "mac" && data.audio_played) {
      macPlayingActive = true;
      xiaoaiPlayingActive = false;
      clearXiaoaiPlayTimer();
      metaTxt = "正在 Mac 播报" + (lastHaUpdatedAt ? (" · " + lastHaUpdatedAt) : "");
    } else if (playbackMode === "xiaoai" && data.audio_played) {
      macPlayingActive = false;
      setXiaoaiPlaying(data.xiaoai_est_sec);
      var modeTxt = (data.xiaoai_mode === "ha_tts") ? "HA声线" : "原声";
      metaTxt = "正在 " + XIAOAI_LABEL + " 播报（" + modeTxt + "）" + (lastHaUpdatedAt ? (" · " + lastHaUpdatedAt) : "");
    } else {
      macPlayingActive = false;
      xiaoaiPlayingActive = false;
      clearXiaoaiPlayTimer();
    }

    showHaQa(qTxt || null, rTxt, metaTxt);
    if (typeof hooks.onHaCompleted === "function") {
      hooks.onHaCompleted();
    }

    if (playbackMode === "ipad" && lastHaClipUrl) {
      playClipOnIpad(lastHaClipUrl, myGen);
      return;
    }
    closeAudioCtx(playCtx);
    playCtx = null;
    phase = "idle";
    renderUi();
  }

  function finishIpadRecording(fromUserGesture) {
    if (phase !== "recording" || activeMicSource !== "ipad") return;
    var target = activeTarget;
    var myGen = opGen;
    var chunks = recChunks;
    var chunkCount = recChunkCount;
    var totalSamples = recTotalSamples;
    var sampleRate = recSampleRate;
    var maxPeak = recMaxPeak;
    var ctxToHandle = recCtx;
    recChunks = [];
    recChunkCount = 0;
    recTotalSamples = 0;
    recMaxPeak = 0;
    recCtx = null;

    releaseRecNodes();

    var durSec = sampleRate > 0 ? (totalSamples / sampleRate) : 0;
    var ctxState = ctxToHandle ? ctxToHandle.state : "";
    if (chunkCount === 0 || durSec < MIN_CAPTURE_SEC) {
      closeAudioCtx(ctxToHandle);
      phase = "idle";
      activeTarget = "";
      activeMicSource = "";
      if (chunkCount === 0 && ctxState && ctxState !== "running") {
        var suspMsg = "话筒音频被 Safari 挂起（" + ctxState + "），请重试或强退重开 Safari";
        if (target === "ha") setHaMeta(suspMsg);
        else setOrcaStatus(suspMsg);
      } else {
        if (target === "ha") setHaMeta("录音时间太短，请说完后再停止");
        else setOrcaStatus("录音时间太短，请说完后再停止");
      }
      renderUi();
      return;
    }
    if (maxPeak < MIN_CAPTURE_PEAK) {
      closeAudioCtx(ctxToHandle);
      phase = "idle";
      activeTarget = "";
      activeMicSource = "";
      var silentMsg = "未检测到有效人声（请检查 Safari 话筒权限或切到 Mac 话筒）";
      if (target === "ha") setHaMeta(silentMsg);
      else setOrcaStatus(silentMsg);
      renderUi();
      return;
    }

    if (target === "ha" && playbackMode === "ipad") {
      if (fromUserGesture) {
        closeAudioCtx(ctxToHandle);
        playCtx = createAudioCtx();
        unlockAudioCtxDummy(playCtx);
      } else {
        playCtx = ctxToHandle;
      }
    } else {
      closeAudioCtx(ctxToHandle);
    }

    phase = "processing";
    if (target === "ha") {
      setHaMeta("正在识别语音…");
    } else {
      setOrcaStatus("正在转写语音…");
    }
    renderUi();

    var wavBlob = encodeWav16kMono(chunks, totalSamples, sampleRate);
    var url = target === "ha"
      ? ("/api/desk/voice/ha-audio?playback=" + encodeURIComponent(playbackMode) + "&language=zh-CN")
      : "/api/desk/voice/transcribe?language=zh";
    var timeoutMs = target === "ha" ? 75000 : 35000;

    var xhr = new XMLHttpRequest();
    uploadXhr = xhr;
    xhr.open("POST", url, true);
    xhr.timeout = timeoutMs;
    xhr.setRequestHeader("Content-Type", "audio/wav");
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) return;
      if (uploadXhr === xhr) uploadXhr = null;
      if (myGen !== opGen) return;
      var data = null;
      if (xhr.responseText) {
        try { data = JSON.parse(xhr.responseText); } catch (e) { data = null; }
      }
      activeTarget = "";
      activeMicSource = "";
      if ((xhr.status || 0) < 200 || (xhr.status || 0) >= 300) {
        closeAudioCtx(playCtx);
        playCtx = null;
        phase = "idle";
        var httpErr = (data && (data.error || data.detail)) ? (data.error || data.detail) : ("HTTP " + (xhr.status || 0));
        if (target === "ha") setHaMeta("语音失败：" + httpErr);
        else setOrcaStatus("转写失败：" + httpErr);
        renderUi();
        return;
      }
      if (target === "orca") {
        phase = "idle";
        if (data && data.ok && data.text) {
          if (typeof hooks.onOrcaTranscript === "function") {
            hooks.onOrcaTranscript(data.text);
          }
          setOrcaStatus("已填入识别文字");
        } else {
          setOrcaStatus("转写失败：" + ((data && data.error) || "未识别到文字"));
        }
        renderUi();
        return;
      }
      handleHaResult(data, myGen, false);
    };
    xhr.ontimeout = function () {
      if (uploadXhr === xhr) uploadXhr = null;
      if (myGen !== opGen) return;
      closeAudioCtx(playCtx);
      playCtx = null;
      phase = "idle";
      activeTarget = "";
      activeMicSource = "";
      if (target === "ha") setHaMeta("语音请求超时");
      else setOrcaStatus("转写请求超时");
      renderUi();
    };
    xhr.onerror = function () {
      if (uploadXhr === xhr) uploadXhr = null;
      if (myGen !== opGen) return;
      closeAudioCtx(playCtx);
      playCtx = null;
      phase = "idle";
      activeTarget = "";
      activeMicSource = "";
      if (target === "ha") setHaMeta("语音上传失败（网络错误）");
      else setOrcaStatus("转写上传失败（网络错误）");
      renderUi();
    };
    xhr.send(wavBlob);
  }

  function startIpadMic(target) {
    if (!canUseIpadMic()) {
      micMode = "mac";
      savePref(MIC_KEY, "mac");
      renderUi();
      startMacMic(target);
      return;
    }
    stopLocalPlayback(true);
    macPlayingActive = false;
    xiaoaiPlayingActive = false;
    clearXiaoaiPlayTimer();
    opGen += 1;
    var myGen = opGen;
    phase = "starting_mic";
    activeTarget = target;
    activeMicSource = "ipad";
    recChunks = [];
    recChunkCount = 0;
    recTotalSamples = 0;
    recMaxPeak = 0;
    recLastLevel = 0;
    recSpeechDetected = false;
    recLastVoiceAt = 0;

    if (target === "ha") setHaMeta("正在打开 iPad 话筒…");
    else setOrcaStatus("正在打开 iPad 话筒…");
    renderUi();

    recCtx = createAudioCtx();
    if (!recCtx) {
      phase = "idle";
      activeTarget = "";
      activeMicSource = "";
      if (target === "ha") setHaMeta("无法创建音频上下文，请切到 Mac 话筒");
      else setOrcaStatus("无法创建音频上下文");
      renderUi();
      return;
    }

    var p;
    try {
      p = window.navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      closeAudioCtx(recCtx);
      recCtx = null;
      phase = "idle";
      activeTarget = "";
      activeMicSource = "";
      if (target === "ha") setHaMeta("无法打开话筒：" + (err && err.message ? err.message : "权限被拒绝"));
      else setOrcaStatus("无法打开话筒");
      renderUi();
      return;
    }

    p.then(function (stream) {
      if (myGen !== opGen || phase !== "starting_mic") {
        var staleTracks = stream && stream.getTracks ? stream.getTracks() : [];
        var si;
        for (si = 0; si < staleTracks.length; si++) {
          try { staleTracks[si].stop(); } catch (e0) {}
        }
        closeAudioCtx(recCtx);
        recCtx = null;
        return;
      }
      recStream = stream;
      unlockAudioCtxDummy(recCtx);
      recSampleRate = recCtx.sampleRate || 44100;
      recSource = recCtx.createMediaStreamSource(stream);
      recProc = recCtx.createScriptProcessor(4096, 1, 1);
      recGain = recCtx.createGain();
      recGain.gain.value = 0;

      recProc.onaudioprocess = function (ev) {
        if (myGen !== opGen || phase !== "recording") return;
        if (ev && ev.outputBuffer) {
          var ch;
          for (ch = 0; ch < ev.outputBuffer.numberOfChannels; ch++) {
            var out = ev.outputBuffer.getChannelData(ch);
            var oi;
            for (oi = 0; oi < out.length; oi++) out[oi] = 0;
          }
        }
        var input = ev.inputBuffer.getChannelData(0);
        var copy = new Float32Array(input.length);
        var sqSum = 0;
        var pk = 0;
        var ii;
        for (ii = 0; ii < input.length; ii++) {
          var v = input[ii];
          copy[ii] = v;
          sqSum += v * v;
          var av = v < 0 ? -v : v;
          if (av > pk) pk = av;
        }
        var rms = Math.sqrt(sqSum / Math.max(1, input.length));
        recChunks.push(copy);
        recChunkCount += 1;
        recTotalSamples += copy.length;
        if (pk > recMaxPeak) recMaxPeak = pk;
        recLastLevel = Math.min(100, Math.round(rms * 520));
        if (rms >= VAD_RMS_THRESHOLD || pk >= VAD_PEAK_THRESHOLD) {
          recSpeechDetected = true;
          recLastVoiceAt = Date.now();
        }
      };

      recSource.connect(recProc);
      recProc.connect(recGain);
      recGain.connect(recCtx.destination);

      phase = "recording";
      recStartedAt = Date.now();
      renderUi();

      recTimer = setInterval(function () {
        if (myGen !== opGen || phase !== "recording") {
          clearRecTimer();
          return;
        }
        var elapsed = Date.now() - recStartedAt;
        var secTxt = (elapsed / 1000).toFixed(1) + "s";
        var lvTxt = recSpeechDetected ? ("音量 " + recLastLevel + "%") : "请说话";
        if (target === "ha") setHaMeta("聆听中 " + secTxt + " · " + lvTxt + "（再点停止）");
        else setOrcaStatus("听写中 " + secTxt + " · " + lvTxt);
        if (elapsed >= MAX_RECORD_MS) {
          finishIpadRecording(false);
          return;
        }
        if (recSpeechDetected && (Date.now() - recLastVoiceAt) >= VAD_SILENCE_MS) {
          finishIpadRecording(false);
        }
      }, 200);
    }, function (err) {
      if (myGen !== opGen) return;
      closeAudioCtx(recCtx);
      recCtx = null;
      phase = "idle";
      activeTarget = "";
      activeMicSource = "";
      var em = (err && (err.name || err.message)) ? (err.name || err.message) : "权限被拒绝";
      if (target === "ha") setHaMeta("话筒打开失败（" + em + "），可切到 Mac 话筒");
      else setOrcaStatus("话筒打开失败：" + em);
      renderUi();
    });
  }

  function pollMacJob(jobId, target, myGen) {
    clearMacPollTimer();
    macPollTimer = setTimeout(function () {
      macPollTimer = null;
      if (myGen !== opGen || macJobId !== jobId) return;
      xhrJson("GET", "/api/desk/voice/mac-mic/jobs/" + encodeURIComponent(jobId), null, 8000, function (err, status, data) {
        if (myGen !== opGen || macJobId !== jobId) return;
        if (err || !data || !data.job) {
          macJobId = "";
          closeAudioCtx(playCtx);
          playCtx = null;
          phase = "idle";
          activeTarget = "";
          activeMicSource = "";
          if (target === "ha") setHaMeta("Mac 录音状态获取失败：" + (err || ""));
          else setOrcaStatus("Mac 听写失败：" + (err || ""));
          renderUi();
          return;
        }
        var job = data.job;
        if (job.state === "recording") {
          phase = "recording";
          var sec = ((job.elapsed_ms || 0) / 1000).toFixed(1) + "s";
          var lv = job.speech_detected ? ("音量 " + (job.level || 0) + "%") : "请对 Mac 说话";
          if (target === "ha") setHaMeta("Mac 聆听中 " + sec + " · " + lv);
          else setOrcaStatus("Mac 听写中 " + sec + " · " + lv);
          renderUi();
          pollMacJob(jobId, target, myGen);
          return;
        }
        if (job.state === "processing") {
          phase = "processing";
          if (target === "ha") setHaMeta("Mac 正在识别与询问 HA…");
          else setOrcaStatus("Mac 正在转写…");
          renderUi();
          pollMacJob(jobId, target, myGen);
          return;
        }
        macJobId = "";
        activeTarget = "";
        activeMicSource = "";
        if (job.state === "cancelled") {
          closeAudioCtx(playCtx);
          playCtx = null;
          phase = "idle";
          renderUi();
          return;
        }
        if (job.state === "error") {
          closeAudioCtx(playCtx);
          playCtx = null;
          phase = "idle";
          if (target === "ha") setHaMeta("Mac 语音失败：" + (job.error || "未知错误"));
          else setOrcaStatus("Mac 转写失败：" + (job.error || "未知错误"));
          renderUi();
          return;
        }
        if (target === "orca") {
          phase = "idle";
          if (job.text && typeof hooks.onOrcaTranscript === "function") {
            hooks.onOrcaTranscript(job.text);
            setOrcaStatus("已填入 Mac 识别文字");
          } else {
            setOrcaStatus("未识别到有效文字");
          }
          renderUi();
          return;
        }
        handleHaResult({
          ok: true,
          stt_text: job.text || "",
          query: job.query || job.text || "",
          reply: job.reply || "",
          clip_url: job.clip_url || "",
          audio_played: !!job.audio_played,
          xiaoai_mode: job.xiaoai_mode || "",
          xiaoai_est_sec: job.xiaoai_est_sec || 0,
          tts_error: job.tts_error || "",
          updated_at: job.updated_at || ""
        }, myGen, false);
      });
    }, 250);
  }

  function startMacMic(target) {
    stopLocalPlayback(true);
    macPlayingActive = false;
    xiaoaiPlayingActive = false;
    clearXiaoaiPlayTimer();
    opGen += 1;
    var myGen = opGen;
    phase = "starting_mic";
    activeTarget = target;
    activeMicSource = "mac";
    if (target === "ha") setHaMeta("正在启动 Mac 麦克风…");
    else setOrcaStatus("正在启动 Mac 麦克风…");
    renderUi();

    var payload = {
      target: target,
      playback: target === "orca" ? "off" : playbackMode,
      language: target === "orca" ? "zh" : "zh-CN"
    };
    xhrJson("POST", "/api/desk/voice/mac-mic/start", payload, 10000, function (err, status, data) {
      if (myGen !== opGen) return;
      if (err || !data || !data.ok || !data.job_id) {
        phase = "idle";
        activeTarget = "";
        activeMicSource = "";
        var msg = err || (data && data.error) || "启动失败";
        if (target === "ha") setHaMeta("Mac 话筒启动失败：" + msg);
        else setOrcaStatus("Mac 话筒启动失败：" + msg);
        renderUi();
        return;
      }
      macJobId = data.job_id;
      phase = "recording";
      renderUi();
      pollMacJob(macJobId, target, myGen);
    });
  }

  function stopMacMic(cancel) {
    var jid = macJobId;
    if (cancel) {
      clearMacPollTimer();
      macJobId = "";
      closeAudioCtx(playCtx);
      playCtx = null;
      phase = "idle";
      activeTarget = "";
      activeMicSource = "";
      renderUi();
    } else if (activeTarget === "ha" && playbackMode === "ipad") {
      closeAudioCtx(playCtx);
      playCtx = createAudioCtx();
      unlockAudioCtxDummy(playCtx);
    }
    if (jid) {
      xhrJson("POST", "/api/desk/voice/mac-mic/stop", { job_id: jid, cancel: !!cancel }, 8000, function () {});
    }
  }

  function toggleMic(target) {
    if (phase === "starting_mic" || phase === "processing") {
      return;
    }
    if (phase === "recording") {
      if (activeTarget !== target) return;
      if (activeMicSource === "ipad") {
        finishIpadRecording(true);
      } else if (activeMicSource === "mac") {
        stopMacMic(false);
      }
      return;
    }
    if (phase === "playing" || macPlayingActive || xiaoaiPlayingActive) {
      stopPlayback(true);
    }
    if (micMode === "ipad" && canUseIpadMic()) {
      startIpadMic(target);
    } else {
      startMacMic(target);
    }
  }

  function askHaText(text) {
    var clean = trimStr(text);
    if (!clean) return;
    if (phase === "starting_mic" || phase === "recording") {
      stopAll();
    } else {
      stopLocalPlayback(true);
    }
    macPlayingActive = false;
    xiaoaiPlayingActive = false;
    clearXiaoaiPlayTimer();
    opGen += 1;
    var myGen = opGen;
    phase = "processing";
    activeTarget = "ha";
    activeMicSource = "";

    if (playbackMode === "ipad") {
      playCtx = createAudioCtx();
      unlockAudioCtxDummy(playCtx);
    }

    showHaQa(clean, "正在询问 HA Assist…", "思考中");
    renderUi();

    xhrJson(
      "POST",
      "/api/desk/voice/ha-ask",
      { text: clean, language: "zh-CN", playback: playbackMode },
      75000,
      function (err, status, data) {
        if (myGen !== opGen) return;
        activeTarget = "";
        if (err) {
          closeAudioCtx(playCtx);
          playCtx = null;
          phase = "idle";
          showHaQa(clean, "请求失败：" + err, "失败");
          renderUi();
          return;
        }
        handleHaResult(data, myGen, true);
      }
    );
  }

  function replayLast() {
    if (phase === "starting_mic" || phase === "recording" || phase === "processing") {
      return;
    }
    if (playbackMode === "xiaoai") {
      if (!lastHaReply) return;
      stopLocalPlayback(true);
      macPlayingActive = false;
      xiaoaiPlayingActive = false;
      clearXiaoaiPlayTimer();
      opGen += 1;
      var rGen = opGen;
      phase = "processing";
      activeTarget = "ha";
      setHaMeta("正在让 " + XIAOAI_LABEL + " 重播…");
      renderUi();
      xhrJson("POST", "/api/desk/voice/xiaoai-speak", { text: lastHaReply }, 35000, function (err, status, data) {
        if (rGen !== opGen) return;
        activeTarget = "";
        phase = "idle";
        if (err || !data || data.ok === false) {
          setHaMeta("重播失败：" + (err || (data && (data.error || data.tts_error)) || "未知错误"));
          renderUi();
          return;
        }
        if (data.xiaoai_mode === "ha_tts" || data.xiaoai_mode === "native") {
          xiaoaiUseTts = (data.xiaoai_mode === "ha_tts");
          xiaoaiTtsLoaded = true;
        }
        setXiaoaiPlaying(data.xiaoai_est_sec);
        var modeTxt = (data.xiaoai_mode === "ha_tts") ? "HA声线" : "原声";
        setHaMeta("正在 " + XIAOAI_LABEL + " 播报（" + modeTxt + "）" + (data.updated_at ? (" · " + data.updated_at) : ""));
        renderUi();
      });
      return;
    }
    if (!lastHaClipUrl) {
      return;
    }
    stopLocalPlayback(true);
    macPlayingActive = false;
    opGen += 1;
    var myGen = opGen;
    playCtx = createAudioCtx();
    unlockAudioCtxDummy(playCtx);
    playClipOnIpad(lastHaClipUrl, myGen);
  }

  function stopAll() {
    opGen += 1;
    abortUpload();
    clearMacPollTimer();
    if (activeMicSource === "ipad") {
      var oldRec = recCtx;
      recCtx = null;
      recChunks = [];
      recChunkCount = 0;
      recTotalSamples = 0;
      releaseRecNodes();
      closeAudioCtx(oldRec);
    } else if (macJobId) {
      var jid = macJobId;
      macJobId = "";
      xhrJson("POST", "/api/desk/voice/mac-mic/stop", { job_id: jid, cancel: true }, 8000, function () {});
    }
    var hadMacPlay = macPlayingActive;
    var hadXiaoaiPlay = xiaoaiPlayingActive;
    macPlayingActive = false;
    xiaoaiPlayingActive = false;
    clearXiaoaiPlayTimer();
    stopLocalPlayback(true);
    if (hadMacPlay || hadXiaoaiPlay) {
      xhrJson("POST", "/api/desk/voice/stop", hadXiaoaiPlay ? { playback: "xiaoai" } : {}, 8000, function () {});
    }
    phase = "idle";
    activeTarget = "";
    activeMicSource = "";
    renderUi();
  }

  function cyclePlayback() {
    var idx = PLAYBACK_ORDER.indexOf(playbackMode);
    var next = PLAYBACK_ORDER[(idx + 1) % PLAYBACK_ORDER.length];
    playbackMode = next;
    savePref(PLAYBACK_KEY, playbackMode);
    if (playbackMode === "off" && (phase === "playing" || macPlayingActive || xiaoaiPlayingActive)) {
      stopPlayback(true);
    }
    if (playbackMode === "xiaoai") {
      syncXiaoaiVoiceState();
    }
    renderUi();
  }

  function toggleMicSource() {
    if (phase === "starting_mic" || phase === "recording") {
      stopAll();
    }
    if (micMode === "mac") {
      if (!canUseIpadMic()) {
        setHaMeta("当前 HTTP 地址不支持浏览器话筒，请用 HTTPS 地址");
        return;
      }
      micMode = "ipad";
    } else {
      micMode = "mac";
    }
    savePref(MIC_KEY, micMode);
    renderUi();
  }

  function bindEvents() {
    var pbBtn = byId("voicePlaybackBtn");
    if (pbBtn) pbBtn.onclick = cyclePlayback;
    var ttsBtn = byId("xiaoaiTtsBtn");
    if (ttsBtn) ttsBtn.onclick = toggleXiaoaiVoice;
    var micBtn = byId("voiceMicBtn");
    if (micBtn) micBtn.onclick = toggleMicSource;
    var haMic = byId("haMicBtn");
    if (haMic) haMic.onclick = function () { toggleMic("ha"); };
    var orcaMic = byId("orcaMicBtn");
    if (orcaMic) orcaMic.onclick = function () { toggleMic("orca"); };
    var replayBtn = byId("haReplayBtn");
    if (replayBtn) replayBtn.onclick = replayLast;
    var stopBtn = byId("haStopBtn");
    if (stopBtn) stopBtn.onclick = function () { stopPlayback(true); };
  }

  window.DeskVoice = {
    init: function (opts) {
      if (opts) {
        if (typeof opts.onHaCompleted === "function") hooks.onHaCompleted = opts.onHaCompleted;
        if (typeof opts.onOrcaTranscript === "function") hooks.onOrcaTranscript = opts.onOrcaTranscript;
      }
      loadPrefs();
      bindEvents();
      renderUi();
      if (playbackMode === "xiaoai") {
        syncXiaoaiVoiceState();
      }
    },
    askHaText: askHaText,
    stopAll: stopAll,
    getState: function () {
      return {
        phase: phase,
        playbackMode: playbackMode,
        micMode: micMode,
        xiaoaiUseTts: xiaoaiUseTts,
        lastHaClipUrl: lastHaClipUrl,
        lastHaReply: lastHaReply
      };
    }
  };
})();
