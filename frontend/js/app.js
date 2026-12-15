(function (global) {
  "use strict";

  if (global.location.hostname === "localhost") {
    var redirectUrl =
      "http://127.0.0.1:" +
      (global.location.port || "8765") +
      global.location.pathname;
    global.location.replace(redirectUrl);
    return;
  }

  var I18N = global.SHADOW_I18N || {};
  var ws = null;
  var reconnectTimer = null;
  var telemetryTimer = null;
  var isThinking = false;
  var voiceSpeaking = false;
  var hudHidden = false;
  var manualShutdown = false;
  var activeStageId = null;
  var activeTaskId = null;
  var voiceSettings = {
    enabled: true,
    online_tts_enabled: true,
    wake_word_enabled: false,
    continuous_mode: false,
    rate: 1.0,
    pitch: 1.0,
    volume: 1.0
  };
  var voiceCapabilities = null;
  var ttsQueue = [];
  var currentAudio = null;
  var sharedAudioEl = typeof Audio !== "undefined" ? new Audio() : null;
  var audioUnlocked = false;
  var currentAudioUrl = null;
  var ttsSessionGen = 0;
  var consecutiveEmptyWebSpeech = 0;
  var liveTalkActive = false;
  var activeSpeechRec = null;
  var liveResumeTimer = null;
  var wsSpeakInFlight = false;

  function unlockBrowserAudio() {
    if (audioUnlocked || !sharedAudioEl) return;
    audioUnlocked = true;
    try {
      var AudioCtx = global.AudioContext || global.webkitAudioContext;
      if (AudioCtx) {
        var ctx = new AudioCtx();
        if (ctx.state === "suspended") ctx.resume().catch(function () {});
      }
      sharedAudioEl.muted = true;
      sharedAudioEl.src =
        "data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";
      var p = sharedAudioEl.play();
      if (p && typeof p.then === "function") {
        p.then(function () {
          sharedAudioEl.pause();
          sharedAudioEl.muted = false;
        }).catch(function () {
          sharedAudioEl.muted = false;
        });
      } else {
        sharedAudioEl.muted = false;
      }
    } catch (_e) {}
  }

  function applyVoiceEnabledState(enabled) {
    voiceSettings.enabled = Boolean(enabled);
    if ($("set-voice-toggle")) $("set-voice-toggle").checked = voiceSettings.enabled;
    if (!voiceSettings.enabled) {
      abortVoicePlayback(false);
    } else {
      setBargeInState(false);
    }
  }

  var moduleCatalog = {
    home: {
      id: "01",
      title: "Home",
      desc: "Boss, move the cursor over the spatial core to explore depth."
    },
    chat: {
      id: "02",
      title: "Chat",
      desc: "Terminal conversation log with tool badges and task progress."
    },
    pc: {
      id: "03",
      title: "PC Monitor",
      desc: "Live Windows CPU, RAM, Disk, Battery, and Uptime telemetry."
    },
    ai: {
      id: "04",
      title: "AI Monitor",
      desc: "Provider priority chain, daily token budgets, and switch history."
    },
    security: {
      id: "05",
      title: "Security & Keys",
      desc: "Tamper-evident hash chain, checksums, and DPAPI key rotation."
    },
    evolution: {
      id: "06",
      title: "Evolution & System",
      desc: "Staged self-evolution diff viewer (not atomic) and rollback controls."
    },
    skills: {
      id: "07",
      title: "Skills",
      desc: "Installed CLI/Python capability packs, enable/disable, uninstall, and stats."
    },
    settings: {
      id: "08",
      title: "Settings",
      desc: "Language, monitor selection, voice toggles, and memory purge."
    }
  };

  function $(id) {
    return document.getElementById(id);
  }

  function clockText() {
    return new Date().toLocaleTimeString("en-GB", { hour12: false });
  }

  function updateClock() {
    if ($("clock")) $("clock").textContent = clockText();
    if ($("date")) {
      $("date").textContent = new Date()
        .toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric" })
        .toUpperCase();
    }
  }

  function logEvent(text) {
    var list = $("events");
    if (!list) return;
    var li = document.createElement("li");
    var tm = document.createElement("time");
    tm.textContent = clockText();
    li.append(tm, document.createTextNode(text));
    list.prepend(li);
    while (list.children.length > 5) {
      list.lastChild.remove();
    }
  }

  function applyI18nStrings() {
    if ($("ui-brand-title") && I18N.appTitle) $("ui-brand-title").textContent = I18N.appTitle;
    if ($("ui-brand-subtitle") && I18N.appSubtitle) {
      $("ui-brand-subtitle").textContent = global.__SHADOW_FALLBACK__
        ? I18N.fallbackSubtitle || "STATIC CONSOLE FALLBACK"
        : I18N.appSubtitle;
    }
    if ($("cmd-input") && I18N.cmdPlaceholder) {
      $("cmd-input").placeholder = I18N.cmdPlaceholder;
    }
    if ($("btn-send-cmd") && I18N.sendLabel) {
      $("btn-send-cmd").textContent = I18N.sendLabel.toUpperCase();
    }
    if ($("btn-voice-input") && I18N.voiceBtnLabel) {
      $("btn-voice-input").textContent = I18N.voiceBtnLabel.toUpperCase();
    }
    if ($("ui-screen-record-warn") && I18N.labels && I18N.labels.screenRecordWarn) {
      $("ui-screen-record-warn").textContent = I18N.labels.screenRecordWarn;
    }
    if (I18N.tabs) {
      document.querySelectorAll("nav button[data-tab]").forEach(function (btn) {
        var key = btn.getAttribute("data-tab");
        if (key && I18N.tabs[key]) btn.textContent = I18N.tabs[key].toUpperCase();
      });
    }
  }

  function checkBrowserSupport() {
    var ua = navigator.userAgent || "";
    var edgeMatch = ua.match(/Edg\/(\d+)/);
    var chromeMatch = ua.match(/Chrome\/(\d+)/);
    var ver = edgeMatch
      ? parseInt(edgeMatch[1], 10)
      : chromeMatch
      ? parseInt(chromeMatch[1], 10)
      : 0;
    if (!ver || ver < 120) {
      showBanner(I18N.browserWarn || "Use Chrome 120+ or Edge 120+.");
    }
  }

  var activeBannerSource = null;

  function showBanner(text, source) {
    var banner = $("hud-banner");
    var bannerText = $("hud-banner-text");
    if (!banner || !bannerText || !text) return;
    activeBannerSource = source || null;
    bannerText.textContent = text;
    banner.classList.remove("hidden");
  }

  function hideBanner(source) {
    if (source && activeBannerSource !== source) return;
    var banner = $("hud-banner");
    var bannerText = $("hud-banner-text");
    if (!banner) return;
    activeBannerSource = null;
    if (bannerText) bannerText.textContent = "";
    banner.classList.add("hidden");
  }

  function setCaption(text) {
    if ($("coreMessage")) $("coreMessage").textContent = text;
  }

  function setFastPathIndicator(isFast) {
    if ($("pill-fastpath")) $("pill-fastpath").classList.toggle("hidden", !isFast);
    if ($("home-fastpath-badge")) $("home-fastpath-badge").classList.toggle("hidden", !isFast);
    if ($("cmd-channel-badge")) {
      $("cmd-channel-badge").textContent = isFast ? "⚡ FAST-PATH" : "READY";
    }
  }

  function setCoreThinking(thinking) {
    isThinking = Boolean(thinking);
    if ($("coreSubStatus")) {
      $("coreSubStatus").textContent = isThinking
        ? "THINKING · REPLYING..."
        : liveTalkActive
        ? "LIVE AGENT · LISTENING LOOP"
        : I18N.appSubtitle || "SPATIAL INTELLIGENCE CONSOLE";
    }
    var box = $("live-dialogue");
    if (!box) return;
    var existing = $("live-thinking-row");
    if (isThinking) {
      if (!existing) {
        var row = document.createElement("div");
        row.id = "live-thinking-row";
        row.className = "live-turn thinking";
        row.textContent = "SHADOW: soch raha hoon...";
        box.appendChild(row);
      }
      box.scrollTop = box.scrollHeight;
    } else if (existing) {
      existing.remove();
    }
  }

  function appendLiveTurn(role, text) {
    var box = $("live-dialogue");
    if (!box || !text) return;
    var existingThinking = $("live-thinking-row");
    if (existingThinking) existingThinking.remove();

    var row = document.createElement("div");
    row.className = "live-turn " + (role === "user" ? "user" : "shadow");
    var prefix = role === "user" ? "Boss: " : "SHADOW: ";
    row.textContent = prefix + text;
    box.appendChild(row);
    while (box.children.length > 8) {
      box.firstChild.remove();
    }
    box.scrollTop = box.scrollHeight;
  }

  function appendChat(role, text, meta) {
    appendLiveTurn(role, text);
    var log = $("chat-log");
    if (!log) return;

    var card = document.createElement("div");
    card.className = "chat-msg " + (role === "user" ? "user" : "shadow");

    var header = document.createElement("div");
    header.className = "chat-meta";

    var left = document.createElement("span");
    var prov = meta && meta.provider ? " · " + meta.provider : "";
    left.textContent = (role === "user" ? "Boss" : "SHADOW") + prov;

    if (meta && meta.fast_path) {
      var fpBadge = document.createElement("span");
      fpBadge.className = "tool-badge";
      fpBadge.textContent = "⚡ " + (I18N.fastPathBadge || "fast-path");
      left.appendChild(fpBadge);
    }
    if (meta && meta.tool) {
      var toolBadge = document.createElement("span");
      toolBadge.className = "tool-badge";
      toolBadge.textContent = "tool: " + meta.tool;
      left.appendChild(toolBadge);
    }
    if (meta && (meta.skill_name || meta.skill)) {
      var skillChatBadge = document.createElement("span");
      skillChatBadge.className = "tool-badge";
      skillChatBadge.textContent = "⚡ skill: " + (meta.skill_name || meta.skill);
      left.appendChild(skillChatBadge);
    }
    if (meta && meta.step_badge) {
      var stepBadge = document.createElement("span");
      stepBadge.className = "tool-badge";
      stepBadge.textContent = meta.step_badge;
      left.appendChild(stepBadge);
    }

    var copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn";
    copyBtn.style.padding = "2px 7px";
    copyBtn.style.fontSize = "8px";
    copyBtn.textContent = I18N.copyLabel || "Copy";
    copyBtn.addEventListener("click", function () {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text);
        copyBtn.textContent = I18N.copiedLabel || "Copied!";
        setTimeout(function () {
          copyBtn.textContent = I18N.copyLabel || "Copy";
        }, 1200);
      }
    });

    header.appendChild(left);
    header.appendChild(copyBtn);

    var body = document.createElement("div");
    body.textContent = text;

    card.appendChild(header);
    card.appendChild(body);
    log.appendChild(card);
    log.scrollTop = log.scrollHeight;
  }

  function updateTelemetryUI(t) {
    if (!t) return;
    var cpuPct = Math.max(0, Math.min(100, Math.round(Number(t.cpu_percent || 0))));
    var ramPct = Math.max(0, Math.min(100, Math.round(Number(t.ram_percent || 0))));
    var diskPct = Math.max(0, Math.min(100, Math.round(Number(t.disk_percent || 0))));
    var batVal =
      t.battery_percent !== null && t.battery_percent !== undefined
        ? Math.max(0, Math.min(100, Math.round(Number(t.battery_percent))))
        : null;

    // Left 01 / SYSTEM MATRIX live bars
    if ($("sys-cpu")) $("sys-cpu").innerHTML = cpuPct + "<small>%</small>";
    if ($("sys-cpu-bar")) $("sys-cpu-bar").style.width = cpuPct + "%";
    if ($("sys-ram")) $("sys-ram").innerHTML = ramPct + "<small>%</small>";
    if ($("sys-ram-bar")) $("sys-ram-bar").style.width = ramPct + "%";
    if ($("sys-disk")) $("sys-disk").innerHTML = diskPct + "<small>%</small>";
    if ($("sys-disk-bar")) $("sys-disk-bar").style.width = diskPct + "%";
    if ($("sys-bat")) $("sys-bat").textContent = batVal !== null ? batVal + "%" : "AC";
    if ($("sys-bat-bar")) $("sys-bat-bar").style.width = (batVal !== null ? batVal : 100) + "%";

    // PC Monitor panel
    if ($("pc-cpu")) $("pc-cpu").textContent = t.cpu_percent + "%";
    if ($("pc-ram")) {
      $("pc-ram").textContent =
        Math.round(t.ram_used_mb) + " / " + Math.round(t.ram_total_mb) + " MB";
    }
    if ($("pc-ram-sub")) {
      $("pc-ram-sub").textContent =
        "Available: " + Math.round(t.ram_available_mb) + " MB (" + t.ram_percent + "%)";
    }
    if ($("pc-disk")) $("pc-disk").textContent = t.disk_free_gb + " GB free";
    if ($("pc-disk-sub")) $("pc-disk-sub").textContent = "Used: " + t.disk_percent + "%";
    if ($("pc-battery")) {
      $("pc-battery").textContent = batVal !== null ? batVal + "%" : "AC Desktop";
    }
    if ($("pc-battery-sub")) {
      $("pc-battery-sub").textContent =
        t.battery_plugged === true
          ? "Charging / Plugged in"
          : t.battery_plugged === false
          ? "On Battery"
          : "No battery sensor";
    }
    if ($("pc-active-window") && t.active_window) {
      $("pc-active-window").textContent = t.active_window;
    }
  }

  function applyStatusPayload(data) {
    if (!data) return;
    if (data.os_profile && data.os_profile.is_legacy_win10) {
      showBanner(data.os_profile.banner || I18N.win10Banner);
    }
    if (data.ollama_installed === false) {
      if (data.mode === "OFFLINE") {
        if ($("pill-provider")) $("pill-provider").textContent = "PROVIDER / TEXT-ONLY";
        if ($("coreProviderLabel")) $("coreProviderLabel").textContent = "LOCAL TEXT";
        if ($("conn-provider")) $("conn-provider").textContent = "TEXT-ONLY";
        if ($("conn-provider-sub")) $("conn-provider-sub").textContent = "Ollama absent (offline)";
      } else {
        if ($("conn-provider-sub")) $("conn-provider-sub").textContent = "Cloud + Voice Ready";
      }
    }
    if (data.mode) {
      if ($("pill-mode")) $("pill-mode").textContent = "MODE / " + data.mode;
      if ($("modeLabel")) $("modeLabel").textContent = data.mode;
      document.querySelectorAll("[data-mode-btn]").forEach(function (btn) {
        btn.classList.toggle("selected", btn.getAttribute("data-mode-btn") === data.mode);
      });
    }
    if (data.language && $("set-language")) {
      $("set-language").value = data.language;
    }
    if ($("pc-uptime") && typeof data.uptime_s === "number") {
      $("pc-uptime").textContent = data.uptime_s + "s";
    }
    if (data.telemetry) {
      updateTelemetryUI(data.telemetry);
    }
  }

  async function refreshStatus() {
    try {
      var res = await fetch("/api/status", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      applyStatusPayload(data);
    } catch (_err) {
      // Transient offline / shutdown handled by WS loop
    }
  }

  async function refreshAIStatus() {
    try {
      var res = await fetch("/api/ai/status", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      var bars = $("ai-budget-bars");
      if (bars && data.budgets) {
        bars.innerHTML = "";
        Object.keys(data.budgets).forEach(function (prov) {
          var b = data.budgets[prov];
          var pct = b.cap > 0 ? Math.min(100, Math.round((b.used / b.cap) * 100)) : 0;
          var wrap = document.createElement("div");
          var lbl = document.createElement("div");
          lbl.className = "sub";
          lbl.textContent = prov.toUpperCase() + ": " + b.used + " / " + b.cap + " (" + pct + "%)";
          var track = document.createElement("div");
          track.className = "track";
          var fill = document.createElement("i");
          fill.style.width = pct + "%";
          track.appendChild(fill);
          wrap.appendChild(lbl);
          wrap.appendChild(track);
          bars.appendChild(wrap);
        });
      }
      if ($("ai-budgets-box")) {
        $("ai-budgets-box").textContent = JSON.stringify(
          { mode: data.mode, ollama: data.ollama },
          null,
          2
        );
      }
      if ($("ai-switches-box")) {
        var switches = data.switch_history || [];
        $("ai-switches-box").textContent = switches.length
          ? switches
              .map(function (s) {
                return s.from + " -> " + s.to + " (" + s.reason + ")";
              })
              .join("\n")
          : "Chain Mode active. No provider failovers recorded.";
      }
      if ($("ai-plan-review-summary") && data.latest_plan_review) {
        $("ai-plan-review-summary").textContent =
          data.latest_plan_review.summary || "Plan Review: 0/10 · 0 warnings";
        if ($("ai-plan-review-list")) {
          var chks = data.latest_plan_review.checks || [];
          $("ai-plan-review-list").textContent = chks.length
            ? chks
                .map(function (c) {
                  return "Check " + c.check_num + " [" + c.status + "]: " + c.reason;
                })
                .join("\n")
            : "No plan reviews recorded yet.";
        }
      }
    } catch (_err) {
      // ignore
    }
  }


  async function uninstallSkill(name) {
    if (!window.confirm("Boss, Level 3 confirm: skill '" + name + "' uninstall karein?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/" + encodeURIComponent(name) + "/uninstall", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Skill '" + name + "' uninstalled cleanly."
          : String(data.detail || "Uninstall failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function installSkillFromPanel() {
    var pathInput = $("skill-install-path");
    var pathVal = pathInput ? pathInput.value.trim() : "";
    if (!pathVal) return;
    if (!window.confirm("Boss, Level 3 confirm: install skill from '" + pathVal + "'?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/install", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: pathVal, confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Installed skill '" + data.name + "' v" + data.version + "."
          : String(data.detail || "Install failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function refreshRecoverableTasks() {
    try {
      var res = await fetch("/api/tasks/recoverable", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      var tasks = data.tasks || [];
      var banner = $("task-resume-banner");
      if (tasks.length > 0 && banner) {
        var t0 = tasks[0];
        activeTaskId = t0.task_id;
        if ($("task-resume-text")) {
          $("task-resume-text").textContent =
            (I18N.taskResumeBanner || "Active task:") +
            " [" +
            t0.state +
            "] " +
            t0.title +
            " (" +
            t0.task_id.slice(0, 8) +
            ")";
        }
        banner.classList.remove("hidden");
        updateTaskProgressUI(t0);
      }
    } catch (_err) {
      // ignore
    }
  }


  async function uninstallSkill(name) {
    if (!window.confirm("Boss, Level 3 confirm: skill '" + name + "' uninstall karein?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/" + encodeURIComponent(name) + "/uninstall", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Skill '" + name + "' uninstalled cleanly."
          : String(data.detail || "Uninstall failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function installSkillFromPanel() {
    var pathInput = $("skill-install-path");
    var pathVal = pathInput ? pathInput.value.trim() : "";
    if (!pathVal) return;
    if (!window.confirm("Boss, Level 3 confirm: install skill from '" + pathVal + "'?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/install", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: pathVal, confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Installed skill '" + data.name + "' v" + data.version + "."
          : String(data.detail || "Install failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  function updateTaskProgressUI(task) {
    if (!task) return;
    var done = Array.isArray(task.completed_steps) ? task.completed_steps.length : 0;
    var pend = Array.isArray(task.pending_steps) ? task.pending_steps.length : 0;
    var total = done + pend;
    var pct = total > 0 ? Math.round((done / total) * 100) : task.state === "COMPLETED" ? 100 : 0;
    if ($("coreTaskLabel")) {
      $("coreTaskLabel").textContent = (task.mode || "CHAIN") + " · " + (task.state || "IDLE");
    }
    if ($("home-task-progress")) $("home-task-progress").style.width = pct + "%";
    if ($("chat-task-badge")) $("chat-task-badge").textContent = (task.state || "READY") + " (" + pct + "%)";
    if ($("chat-task-progress")) $("chat-task-progress").style.width = pct + "%";
    if ($("pill-exec")) {
      $("pill-exec").textContent =
        task.mode === "SWARM" ? I18N.swarmModeLabel || "SWARM MODE" : I18N.chainModeLabel || "CHAIN MODE";
    }
  }

  async function refreshMonitors() {
    try {
      var res = await fetch("/api/vision/monitors", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      var mons = data.monitors || [];
      var sel = $("set-monitor-select");
      if (sel && mons.length) {
        sel.innerHTML = "";
        mons.forEach(function (m) {
          var opt = document.createElement("option");
          opt.value = String(m.index);
          opt.textContent = "Monitor " + m.index + " (" + m.width + "x" + m.height + ")";
          if (m.index === data.selected) opt.selected = true;
          sel.appendChild(opt);
        });
      }
      if ($("set-monitors-list")) {
        $("set-monitors-list").textContent =
          "Detected monitors: " +
          (mons.length
            ? mons
                .map(function (m) {
                  return "#" + m.index + " " + m.width + "x" + m.height;
                })
                .join(", ")
            : "none");
      }
    } catch (_err) {
      // ignore
    }
  }


  async function uninstallSkill(name) {
    if (!window.confirm("Boss, Level 3 confirm: skill '" + name + "' uninstall karein?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/" + encodeURIComponent(name) + "/uninstall", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Skill '" + name + "' uninstalled cleanly."
          : String(data.detail || "Uninstall failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function installSkillFromPanel() {
    var pathInput = $("skill-install-path");
    var pathVal = pathInput ? pathInput.value.trim() : "";
    if (!pathVal) return;
    if (!window.confirm("Boss, Level 3 confirm: install skill from '" + pathVal + "'?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/install", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: pathVal, confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Installed skill '" + data.name + "' v" + data.version + "."
          : String(data.detail || "Install failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function refreshSecurityStatus() {
    try {
      var res = await fetch("/api/security/status", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      if ($("sec-chain-status")) {
        $("sec-chain-status").textContent = data.ok
          ? "Tamper-Evident Ledger & Files: VERIFIED (not tamper-proof)"
          : data.alert || "Tampering detected!";
      }
      if ($("sec-lock-status")) {
        $("sec-lock-status").textContent = data.tamper_locked
          ? "Level 2/3 Actions: LOCKED (Tamper Alert)"
          : "Level 2/3 Actions: UNLOCKED";
      }
      if (data.tamper_locked && data.alert) {
        showBanner(data.alert, "tamper");
      } else {
        hideBanner("tamper");
      }
      if ($("sec-checksums") && data.protected_files) {
        var lines = Object.keys(data.protected_files).map(function (k) {
          return k + " : " + String(data.protected_files[k]).slice(0, 16) + "...";
        });
        $("sec-checksums").textContent = lines.join("\n") || "Baseline empty.";
      }
      if ($("sec-providers-status") && data.configured_providers) {
        var provs = Object.keys(data.configured_providers).map(function (p) {
          return p + "=" + (data.configured_providers[p] ? "DPAPI_SET" : "UNSET");
        });
        $("sec-providers-status").textContent = "DPAPI Keys: " + provs.join(" | ");
      }
      if ($("sec-cloud-history") && Array.isArray(data.cloud_upload_history)) {
        var logs = data.cloud_upload_history.map(function (item) {
          return (
            item.timestamp_utc +
            " | " +
            item.provider +
            " | " +
            item.content_type +
            " | " +
            item.decision +
            " | sha256=" +
            String(item.content_sha256).slice(0, 14) +
            "..."
          );
        });
        $("sec-cloud-history").textContent = logs.join("\n") || "No cloud uploads recorded.";
      }
    } catch (_err) {
      // ignore
    }
  }


  async function uninstallSkill(name) {
    if (!window.confirm("Boss, Level 3 confirm: skill '" + name + "' uninstall karein?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/" + encodeURIComponent(name) + "/uninstall", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Skill '" + name + "' uninstalled cleanly."
          : String(data.detail || "Uninstall failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function installSkillFromPanel() {
    var pathInput = $("skill-install-path");
    var pathVal = pathInput ? pathInput.value.trim() : "";
    if (!pathVal) return;
    if (!window.confirm("Boss, Level 3 confirm: install skill from '" + pathVal + "'?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/install", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: pathVal, confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Installed skill '" + data.name + "' v" + data.version + "."
          : String(data.detail || "Install failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function refreshEvolutionStatus() {
    try {
      var res = await fetch("/api/evolution/status", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      if ($("evo-status-line")) {
        $("evo-status-line").textContent = data.evolution_halted
          ? "HALTED for this session (second rollback occurred)."
          : "Ready (Staged flow — NOT atomic; retention " + data.retention_limit + " backups)";
      }
      if ($("evo-backups-line")) {
        $("evo-backups-line").textContent =
          "pre_promote backups (" +
          (data.backups ? data.backups.length : 0) +
          "): " +
          (data.backups && data.backups.length ? data.backups.join(", ") : "none");
      }
      if ($("evo-proposals")) {
        var props = (data.proposals || []).map(function (p) {
          return "[" + p.status + "] " + p.module + ": " + p.summary;
        });
        $("evo-proposals").textContent = props.join("\n") || "No active bug proposals.";
      }
      var pendingStaged = (data.staged || []).filter(function (s) {
        return s.status === "awaiting_approval";
      });
      if (pendingStaged.length > 0) {
        var s0 = pendingStaged[0];
        activeStageId = s0.stage_id;
        var diffParts = Object.keys(s0.unified_diffs || {}).map(function (k) {
          return s0.unified_diffs[k] || "--- " + k + " (modified)";
        });
        if ($("evo-diff-viewer")) {
          $("evo-diff-viewer").textContent = diffParts.join("\n") || "No diff text.";
        }
      } else {
        activeStageId = null;
        if ($("evo-diff-viewer")) {
          $("evo-diff-viewer").textContent = "No staged rebuild awaiting Level 3 approval.";
        }
      }
    } catch (_err) {
      // ignore
    }
  }

  async function refreshSkillsStatus() {
    try {
      var res = await fetch("/api/skills", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      var skills = data.skills || [];
      var box = $("skills-list-box");
      if (box) {
        box.innerHTML = "";
        if (!skills.length) {
          box.innerHTML = '<p class="sub">No skills installed in workspace/skills/.</p>';
        }
        skills.forEach(function (sk) {
          var row = document.createElement("div");
          row.className = "data-line";
          row.style.flexWrap = "wrap";
          row.style.gap = "6px";

          var label = document.createElement("span");
          label.textContent =
            sk.name +
            " v" +
            sk.version +
            " [L" +
            sk.level +
            " · " +
            (sk.enabled ? "ON" : "OFF") +
            " · runs=" +
            sk.use_count +
            "]";

          var actions = document.createElement("span");
          actions.style.display = "flex";
          actions.style.gap = "6px";

          var toggleBtn = document.createElement("button");
          toggleBtn.type = "button";
          toggleBtn.className = "btn";
          toggleBtn.textContent = sk.enabled ? "Disable" : "Enable";
          toggleBtn.addEventListener("click", function () {
            toggleSkill(sk.name, !sk.enabled);
          });

          var delBtn = document.createElement("button");
          delBtn.type = "button";
          delBtn.className = "btn amber";
          delBtn.textContent = "Uninstall";
          delBtn.addEventListener("click", function () {
            uninstallSkill(sk.name);
          });

          actions.appendChild(toggleBtn);
          actions.appendChild(delBtn);
          row.appendChild(label);
          row.appendChild(actions);
          box.appendChild(row);
        });
      }
      if ($("skills-stats-box")) {
        $("skills-stats-box").textContent = skills.length
          ? skills
              .map(function (sk) {
                return (
                  sk.name +
                  ": uses=" +
                  sk.use_count +
                  ", ok=" +
                  sk.success_count +
                  ", fail=" +
                  sk.failure_count
                );
              })
              .join("\n")
          : "No skill usage recorded yet.";
      }
    } catch (_err) {
      // ignore
    }
  }

  async function toggleSkill(name, enabled) {
    try {
      var res = await fetch("/api/skills/" + encodeURIComponent(name) + "/disable", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: Boolean(enabled) }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Skill '" + name + "' -> " + (enabled ? "enabled" : "disabled") + "."
          : String(data.detail || "Toggle failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function uninstallSkill(name) {
    if (!window.confirm("Boss, Level 3 confirm: skill '" + name + "' uninstall karein?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/" + encodeURIComponent(name) + "/uninstall", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Skill '" + name + "' uninstalled cleanly."
          : String(data.detail || "Uninstall failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function installSkillFromPanel() {
    var pathInput = $("skill-install-path");
    var pathVal = pathInput ? pathInput.value.trim() : "";
    if (!pathVal) return;
    if (!window.confirm("Boss, Level 3 confirm: install skill from '" + pathVal + "'?")) {
      return;
    }
    try {
      var res = await fetch("/api/skills/install", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: pathVal, confirmed: true, level3_approved: true }),
      });
      var data = await res.json();
      if ($("skills-action-msg")) {
        $("skills-action-msg").textContent = res.ok
          ? "Installed skill '" + data.name + "' v" + data.version + "."
          : String(data.detail || "Install failed.");
      }
      refreshSkillsStatus();
    } catch (_err) {
      // ignore
    }
  }

  async function setMode(mode) {
    try {
      var res = await fetch("/api/mode", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: mode })
      });
      if (res.ok) {
        var data = await res.json();
        applyStatusPayload({ mode: data.mode });
        logEvent("Mode switched to " + data.mode);
      }
    } catch (_err) {
      setCaption("Boss, mode update failed.");
    }
  }

  function setHudVisibility(hidden) {
    hudHidden = Boolean(hidden);
    var shell = document.querySelector(".shell");
    var pill = $("hud-restore-pill");
    if (shell) shell.classList.toggle("hud-hidden", hudHidden);
    if (pill) pill.classList.toggle("hidden", !hudHidden);
    if (!hudHidden && $("cmd-input")) {
      $("cmd-input").focus();
    }
  }

  function applyHudAction(action) {
    if (!action) return;
    if (action === "hide") {
      setHudVisibility(true);
    } else if (action === "show") {
      setHudVisibility(false);
    } else if (action === "shutdown") {
      manualShutdown = true;
      setHudVisibility(false);
      clearTimeout(reconnectTimer);
      clearInterval(telemetryTimer);
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.close();
      }
      if ($("pill-ws")) $("pill-ws").textContent = I18N.wsStopped || "SHADOW Stopped";
      if ($("ws-light")) $("ws-light").className = "status-light warn";
      showBanner(
        (I18N.phaseNotice && I18N.phaseNotice.shadowShutdown) ||
          "Boss, SHADOW band ho gaya hai."
      );
    }
  }

  async function triggerSelfShutdown() {
    var ok = await sendCommand("shutdown shadow");
    if (!ok) {
      try {
        await fetch("/api/shutdown", { method: "POST", credentials: "same-origin" });
        applyHudAction("shutdown");
      } catch (_err) {
        setCaption("Boss, SHADOW server pehle se band hai.");
      }
    }
  }

  async function sendCommand(rawText) {
    var text = (rawText || "").trim();
    if (!text) return false;
    unlockBrowserAudio();
    abortVoicePlayback(false);
    appendChat("user", text);
    logEvent("Command: " + text.slice(0, 40));
    setCoreThinking(true);

    if (ws && ws.readyState === WebSocket.OPEN) {
      try {
        wsSpeakInFlight = Boolean(voiceSettings.enabled);
        ws.send(
          JSON.stringify({
            type: "command",
            text: text,
            speak: wsSpeakInFlight
          })
        );
        return true;
      } catch (_wsErr) {
        wsSpeakInFlight = false;
      }
    }

    try {
      var res = await fetch("/api/chat", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: text })
      });
      var data = await res.json();
      var reply = data.reply || data.detail || "No response.";
      setCaption(reply);
      setFastPathIndicator(Boolean(data.fast_path));
      if (data.provider) {
        var pUp = String(data.provider).toUpperCase();
        if ($("pill-provider")) $("pill-provider").textContent = "PROVIDER / " + pUp;
        if ($("coreProviderLabel")) $("coreProviderLabel").textContent = pUp;
        if ($("conn-provider")) $("conn-provider").textContent = pUp;
      }
      if (data.stats) updateTelemetryUI(data.stats);
      appendChat("shadow", reply, {
        fast_path: Boolean(data.fast_path),
        provider: data.provider || "local",
        tool: data.tool || null
      });
      logEvent((data.fast_path ? "⚡ " : "") + "Reply via " + (data.provider || "local"));
      if (data.hud_action) applyHudAction(data.hud_action);
      if (data.open_key_rotation_modal) switchTab("security");
      if (data.open_evolution_panel) switchTab("evolution");
      if (data.open_storage_wipe_modal) {
        switchTab("settings");
        if ($("wipe-confirm-input")) $("wipe-confirm-input").focus();
      }
      if (data.storage) renderStorageBars(data.storage);
      if (typeof data.voice_enabled === "boolean") {
        applyVoiceEnabledState(data.voice_enabled);
      }
      if (voiceSettings.enabled && reply) {
        speakReplyText(reply);
      } else if (liveTalkActive) {
        scheduleLiveResume();
      }
      return true;
    } catch (_err) {
      setCaption("Boss, server se connection toot gaya.");
      return false;
    } finally {
      setCoreThinking(false);
    }
  }

  function connectWebSocket() {
    var wsStatus = $("pill-ws");
    var wsLight = $("ws-light");
    var proto = global.location.protocol === "https:" ? "wss://" : "ws://";
    var url = proto + global.location.host + "/ws";
    ws = new WebSocket(url);

    ws.addEventListener("open", function () {
      if (wsStatus) wsStatus.textContent = I18N.wsConnected || "WS: Connected";
      if (wsLight) wsLight.className = "status-light";
      logEvent("Authenticated WebSocket connected");
    });

    ws.addEventListener("message", function (evt) {
      try {
        var msg = JSON.parse(evt.data);
        if (msg.type === "telemetry") {
          updateTelemetryUI(msg.data);
        } else if (msg.type === "hello") {
          applyStatusPayload(msg);
        } else if (msg.type === "status") {
          if (msg.state === "thinking") setCoreThinking(true);
        } else if (msg.type === "reply_chunk" && msg.text) {
          setCaption(msg.text);
          var thRow = $("live-thinking-row");
          if (thRow) thRow.textContent = "SHADOW: " + msg.text;
        } else if (msg.type === "reply") {
          setCoreThinking(false);
          setCaption(msg.text);
          setFastPathIndicator(Boolean(msg.fast_path));
          if (msg.provider) {
            var pUpWs = String(msg.provider).toUpperCase();
            if ($("pill-provider")) $("pill-provider").textContent = "PROVIDER / " + pUpWs;
            if ($("coreProviderLabel")) $("coreProviderLabel").textContent = pUpWs;
            if ($("conn-provider")) $("conn-provider").textContent = pUpWs;
          }
          appendChat("shadow", msg.text, msg);
          logEvent((msg.fast_path ? "⚡ " : "") + "Reply via " + (msg.provider || "ws"));
          if (msg.hud_action) applyHudAction(msg.hud_action);
          if (msg.open_key_rotation_modal) switchTab("security");
          if (msg.open_evolution_panel) switchTab("evolution");
          if (msg.open_storage_wipe_modal) {
            switchTab("settings");
            if ($("wipe-confirm-input")) $("wipe-confirm-input").focus();
          }
          if (msg.storage) renderStorageBars(msg.storage);
          if (typeof msg.voice_enabled === "boolean") {
            applyVoiceEnabledState(msg.voice_enabled);
          }
          var alreadySpoken = Boolean(msg.streamed_tts) || wsSpeakInFlight;
          wsSpeakInFlight = false;
          if (voiceSettings.enabled && msg.text) {
            if (!alreadySpoken) {
              speakReplyText(msg.text);
            }
          } else if (liveTalkActive) {
            scheduleLiveResume();
          }
        } else if (msg.type === "STORAGE_WARN" && msg.data) {
          var warnMsg = msg.data.warning_message || "Boss, SHADOW storage >80% cap par hai. Cleanup chalao?";
          showBanner(warnMsg, "storage");
          logEvent("STORAGE_WARN (" + (msg.data.usage_percent || 80) + "%)");
        } else if (msg.type === "tts_chunk") {
          handleIncomingTTSChunk(msg);
        } else if (msg.type === "barge_in_ack") {
          setBargeInState(false);
        } else if (
          msg.type === "PLAN_STEP_START" ||
          msg.type === "PLAN_STEP_VERIFIED" ||
          msg.type === "PLAN_STEP_FAILED"
        ) {
          var stepLabel = msg.step_index ? "Step " + msg.step_index : "Step";
          var stateTag =
            msg.type === "PLAN_STEP_START"
              ? "START"
              : msg.type === "PLAN_STEP_VERIFIED"
                ? "VERIFIED"
                : "FAILED";
          var stepText = msg.detail || msg.title || stateTag;
          if (msg.type === "PLAN_STEP_START" && Array.isArray(msg.plan) && msg.plan.length) {
            var numbered = msg.plan.map(function (p, i) {
              return (i + 1) + ") " + p;
            });
            stepText = "Plan: " + numbered.join(" ") + "\n" + stepText;
          }
          appendChat("shadow", stepText, {
            provider: "execution-loop",
            step_badge: stepLabel + " · " + stateTag,
          });
        }
      } catch (_err) {
        // Ignore malformed frame
      }
    });

    ws.addEventListener("close", function (evt) {
      if (manualShutdown) return;
      if (wsStatus) {
        wsStatus.textContent =
          evt.code === 4401
            ? I18N.wsUnauthorized || "WS: Auth Required"
            : I18N.wsDisconnected || "WS: Reconnecting...";
      }
      if (wsLight) wsLight.className = "status-light warn";
      if (evt.code !== 4401) {
        clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(connectWebSocket, 2500);
      }
    });
  }

  // Exact 5-Layer 2D Canvas Spatial Intelligence Renderer + Wireframe Terrain (No WebGL)
  function initSpatialCanvas() {
    if (global.__SHADOW_FALLBACK__) return;
    var coreEl = $("core");
    var c = $("scene");
    var f = $("terrain");
    if (!coreEl || !c || !f) return;

    var ctx = c.getContext("2d");
    var fc = f.getContext("2d");
    if (!ctx || !fc) {
      global.location.replace("/fallback.html");
      return;
    }

    var reduced = global.matchMedia("(prefers-reduced-motion: reduce)");
    var held = reduced.matches;
    var depth = 0.65;
    var mx = 0;
    var my = 0;
    var px = 0;
    var py = 0;
    var t = 0;
    var pulse = -1;
    var previous = 0;
    var w = 0;
    var h = 0;
    var fw = 0;
    var fh = 0;

    function holdUI() {
      if ($("hold")) {
        $("hold").textContent = held ? "RESUME" : "HOLD";
        $("hold").setAttribute("aria-pressed", String(held));
      }
      if ($("motionState")) $("motionState").textContent = held ? "PAUSED" : "ACTIVE";
    }
    holdUI();

    if ($("hold")) {
      $("hold").addEventListener("click", function () {
        held = !held;
        holdUI();
        logEvent(held ? "Spatial motion paused" : "Spatial motion resumed");
      });
    }
    if ($("depth")) {
      $("depth").addEventListener("input", function (e) {
        depth = Number(e.target.value) / 100;
      });
    }
    if ($("scan")) {
      $("scan").addEventListener("click", function () {
        pulse = 0;
        logEvent("Spatial scan pulse triggered");
        setCaption("SCAN PULSE ACTIVE");
      });
    }
    if ($("reset")) {
      $("reset").addEventListener("click", function () {
        depth = 0.65;
        if ($("depth")) $("depth").value = 65;
        mx = 0;
        my = 0;
        px = 0;
        py = 0;
        t = 0;
        pulse = -1;
        held = reduced.matches;
        holdUI();
        setCaption(I18N.greeting || "Boss, SHADOW Spatial Console online hai.");
        logEvent("Spatial perspective reset");
      });
    }

    reduced.addEventListener("change", function (e) {
      held = e.matches;
      holdUI();
    });

    coreEl.addEventListener("mousemove", function (e) {
      var r = coreEl.getBoundingClientRect();
      mx = (e.clientX - r.left) / Math.max(1, r.width) - 0.5;
      my = (e.clientY - r.top) / Math.max(1, r.height) - 0.5;
      if ($("orb-parallax-label")) {
        $("orb-parallax-label").textContent =
          "PARALLAX: " + Math.round(mx * 100) + ", " + Math.round(my * 100);
      }
    });
    coreEl.addEventListener("mouseleave", function () {
      mx = 0;
      my = 0;
    });

    function resize() {
      var d = Math.min(global.devicePixelRatio || 1, 1.5);
      w = c.clientWidth;
      h = c.clientHeight;
      fw = f.clientWidth;
      fh = f.clientHeight;
      [
        [c, ctx, w, h],
        [f, fc, fw, fh]
      ].forEach(function (pair) {
        var el = pair[0];
        var g = pair[1];
        var ww = pair[2];
        var hh = pair[3];
        el.width = Math.max(1, Math.round(ww * d));
        el.height = Math.max(1, Math.round(hh * d));
        g.setTransform(d, 0, 0, d, 0, 0);
      });
    }

    var ro = new ResizeObserver(resize);
    ro.observe(coreEl);
    var terrainEl = document.querySelector(".terrain");
    if (terrainEl) ro.observe(terrainEl);
    resize();

    var pts = [];
    for (var i = 0; i < 640; i++) {
      var yy = 1 - (2 * (i + 0.5)) / 640;
      var rr = Math.sqrt(1 - yy * yy);
      var aa = i * 2.399963;
      pts.push([Math.cos(aa) * rr, yy, Math.sin(aa) * rr]);
    }

    function drawCore(dt) {
      ctx.clearRect(0, 0, w, h);
      if (w < 1 || h < 1) return;
      var smoothing = 1 - Math.exp(-dt * 5);
      px += (mx - px) * smoothing;
      py += (my - py) * smoothing;

      var R = Math.min(w * 0.215, h * 0.247);
      var cx = w * 0.5 + px * 22 * depth;
      var cy = h * 0.44 + py * 16 * depth;
      var speedMul = isThinking ? 2.4 : (voiceSpeaking ? 1.65 : 1.0);
      var yaw = t * 0.13 * speedMul + px * depth * 0.8;
      var tilt = 0.16 + py * depth * 0.65;

      function project(x, y, z, rot, pitch) {
        var rotation = rot !== undefined ? rot : yaw;
        var pt = pitch !== undefined ? pitch : tilt;
        var xx = x * Math.cos(rotation) + z * Math.sin(rotation);
        var zz = -x * Math.sin(rotation) + z * Math.cos(rotation);
        var y2 = y * Math.cos(pt) - zz * Math.sin(pt);
        var z2 = y * Math.sin(pt) + zz * Math.cos(pt);
        var persp = 4 / (4 - z2 * depth * 0.6);
        return [cx + xx * R * persp, cy + y2 * R * persp, z2, persp];
      }

      var glow = ctx.createRadialGradient(cx, cy, 0, cx, cy, R * 2.1);
      glow.addColorStop(0, isThinking ? "#ffc27c24" : (voiceSpeaking ? "#66dbfa2a" : "#2d8dad19"));
      glow.addColorStop(0.5, "#1b83aa16");
      glow.addColorStop(1, "#00000000");
      ctx.fillStyle = glow;
      ctx.fillRect(0, 0, w, h);

      // Layer 1: Fine background grid with independent cursor parallax
      ctx.strokeStyle = "#35647816";
      ctx.lineWidth = 0.6;
      for (var gx = -30; gx < w + 30; gx += 36) {
        ctx.beginPath();
        ctx.moveTo(gx - px * 8, 35);
        ctx.lineTo(gx - px * 8, h - 65);
        ctx.stroke();
      }
      for (var gy = 40; gy < h - 60; gy += 36) {
        ctx.beginPath();
        ctx.moveTo(20, gy - py * 8);
        ctx.lineTo(w - 20, gy - py * 8);
        ctx.stroke();
      }

      // Layer 2: Holographic projection platform
      var fy = cy + R * 1.37;
      ctx.save();
      ctx.translate(cx, fy);
      for (var ri = 0; ri < 4; ri++) {
        ctx.beginPath();
        ctx.ellipse(0, 0, R * (1.12 + ri * 0.17), R * (0.18 + ri * 0.045), 0, 0, Math.PI * 2);
        ctx.strokeStyle = ri === 1 ? "#76d9f26b" : "#426f874c";
        ctx.lineWidth = ri === 1 ? 1.5 : 0.7;
        ctx.stroke();
      }
      ctx.restore();

      var beam = ctx.createLinearGradient(0, cy, 0, fy);
      beam.addColorStop(0, "#62d3f000");
      beam.addColorStop(1, "#62d3f012");
      ctx.beginPath();
      ctx.moveTo(cx - R * 0.67, cy);
      ctx.lineTo(cx - R * 1.1, fy);
      ctx.quadraticCurveTo(cx, fy + R * 0.2, cx + R * 1.1, fy);
      ctx.lineTo(cx + R * 0.67, cy);
      ctx.closePath();
      ctx.fillStyle = beam;
      ctx.fill();

      // Layers 3 & 4: Depth-sorted 640-point particle sphere + 3 tilted orbital rings
      var segments = [];
      function ring(radius, pitch, spin, color) {
        for (var k = 0; k < 160; k++) {
          var a = (k * Math.PI * 2) / 160;
          var b = ((k + 1) * Math.PI * 2) / 160;
          var A = project(
            Math.cos(a) * radius,
            Math.sin(a) * radius * Math.cos(pitch),
            Math.sin(a) * radius * Math.sin(pitch),
            spin,
            tilt
          );
          var B = project(
            Math.cos(b) * radius,
            Math.sin(b) * radius * Math.cos(pitch),
            Math.sin(b) * radius * Math.sin(pitch),
            spin,
            tilt
          );
          segments.push({ a: A, b: B, z: (A[2] + B[2]) / 2, color: color, thick: k % 40 < 25 });
        }
      }
      ring(1.2, 0.58, t * 0.08 * speedMul, "cyan");
      ring(1.43, 1.06, -t * 0.065 * speedMul + 0.8, "cyan");
      ring(1.16, -0.8, t * 0.09 * speedMul + 1.8, "amber");

      var particles = pts.map(function (p) {
        var q = project(p[0], p[1], p[2]);
        return { p: q, z: q[2] };
      });
      var elements = segments.concat(particles).sort(function (a, b) {
        return a.z - b.z;
      });

      for (var ei = 0; ei < elements.length; ei++) {
        var el = elements[ei];
        var alpha = Math.max(0.09, Math.min(0.85, 0.38 + el.z * 0.29));
        if (el.a) {
          ctx.strokeStyle =
            el.color === "amber"
              ? "rgba(246,186,117," + alpha * 0.7 + ")"
              : "rgba(134,225,250," + alpha + ")";
          ctx.lineWidth = el.thick ? 1.1 : 0.45;
          ctx.beginPath();
          ctx.moveTo(el.a[0], el.a[1]);
          ctx.lineTo(el.b[0], el.b[1]);
          ctx.stroke();
        } else {
          var sx = el.p[0];
          var sy = el.p[1];
          var sz = el.p[2];
          var ss = el.p[3];
          ctx.fillStyle = "rgba(168,235,255," + alpha + ")";
          ctx.beginPath();
          ctx.arc(sx, sy, (sz > 0 ? 1.05 : 0.6) * ss, 0, Math.PI * 2);
          ctx.fill();
        }
      }

      // Layer 5: Front-facing segmented reactor dial
      for (var ti = 0; ti < 100; ti++) {
        var ta = (ti * Math.PI) / 50 + t * 0.017;
        var tr = R * 1.59;
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(ta) * tr, cy + Math.sin(ta) * tr);
        var tout = tr + (ti % 5 === 0 ? 7 : 3);
        ctx.lineTo(cx + Math.cos(ta) * tout, cy + Math.sin(ta) * tout);
        ctx.strokeStyle = ti % 5 === 0 ? "#87bdcf99" : "#38718a66";
        ctx.lineWidth = ti % 5 === 0 ? 1 : 0.6;
        ctx.stroke();
      }
      for (var ji = 0; ji < 3; ji++) {
        var ja = t * 0.1 + (ji * Math.PI * 2) / 3;
        ctx.beginPath();
        ctx.arc(cx, cy, R * 1.52, ja, ja + 0.65);
        ctx.strokeStyle = "#91e8ff88";
        ctx.lineWidth = 2;
        ctx.stroke();
      }

      if (pulse >= 0) {
        pulse += dt * 0.55;
        var pa = Math.max(0, 1 - pulse);
        ctx.beginPath();
        ctx.ellipse(
          cx,
          cy,
          R * (0.3 + pulse * 2.2),
          R * (0.3 + pulse * 2.2) * 0.78,
          0,
          0,
          Math.PI * 2
        );
        ctx.strokeStyle = "rgba(177,243,255," + pa + ")";
        ctx.lineWidth = 2;
        ctx.stroke();
        if (pulse >= 1) {
          pulse = -1;
          setCaption("SCAN PULSE COMPLETE");
        }
      }
    }

    function drawTerrain() {
      fc.clearRect(0, 0, fw, fh);
      if (fw < 1 || fh < 1) return;
      function tp(x, z) {
        var scale = 1 / (1 + z * 0.065);
        var wave = Math.sin(x * 0.5 + t * 0.5) * Math.cos(z * 0.45 + t * 0.2);
        return [
          fw / 2 + x * fw * 0.043 * scale,
          fh * 0.2 + (12 - z) * fh * 0.047 - wave * fh * 0.1 * scale
        ];
      }
      fc.lineWidth = 0.7;
      for (var z = 0; z <= 12; z++) {
        fc.strokeStyle = "rgba(99,185,218," + (0.52 - z * 0.025) + ")";
        fc.beginPath();
        for (var x = -15; x <= 15; x++) {
          var q = tp(x, z);
          if (x === -15) fc.moveTo(q[0], q[1]);
          else fc.lineTo(q[0], q[1]);
        }
        fc.stroke();
      }
      fc.strokeStyle = "#4b91ad55";
      for (var x2 = -15; x2 <= 15; x2++) {
        fc.beginPath();
        for (var z2 = 0; z2 <= 12; z2++) {
          var q2 = tp(x2, z2);
          if (z2 === 0) fc.moveTo(q2[0], q2[1]);
          else fc.lineTo(q2[0], q2[1]);
        }
        fc.stroke();
      }
      var marker = tp(3, 5);
      fc.fillStyle = "#ffd19a";
      fc.fillRect(marker[0] - 2, marker[1] - 2, 4, 4);
    }

    function frame(now) {
      global.requestAnimationFrame(frame);
      if (document.hidden) {
        previous = now;
        return;
      }
      if (now - previous < 33) return;
      var dt = Math.min((now - previous) / 1000, 0.065);
      previous = now;
      if (!held) t += dt;
      drawCore(dt);
      drawTerrain();
    }
    global.requestAnimationFrame(frame);
  }

  function switchTab(target) {
    document.querySelectorAll("nav button[data-tab]").forEach(function (b) {
      var isMatch = b.getAttribute("data-tab") === target;
      b.setAttribute("aria-pressed", String(isMatch));
      b.classList.toggle("active", isMatch);
    });
    document.querySelectorAll("#core [data-panel]").forEach(function (p) {
      var isMatch = p.getAttribute("data-panel") === target;
      if (p.classList.contains("core-home-layer")) {
        p.classList.toggle("hidden", !isMatch);
      } else {
        p.classList.toggle("active", isMatch);
      }
    });

    var info = moduleCatalog[target] || moduleCatalog.home;
    if ($("moduleId")) $("moduleId").textContent = info.id;
    if ($("moduleTitle")) $("moduleTitle").textContent = info.title;
    if ($("moduleText")) $("moduleText").textContent = info.desc;

    if (target === "ai") refreshAIStatus();
    if (target === "security") refreshSecurityStatus();
    if (target === "evolution") refreshEvolutionStatus();
    if (target === "skills") refreshSkillsStatus();
    if (target === "settings") {
      refreshMonitors();
      refreshVoiceStatus();
      refreshStorageStatus();
    }
  }

  function setBargeInState(speaking) {
    voiceSpeaking = Boolean(speaking);
    if ($("btn-barge-in")) {
      $("btn-barge-in").classList.toggle("hidden", !voiceSpeaking);
    }
    if ($("conn-voice-state")) {
      if (voiceSpeaking) {
        $("conn-voice-state").textContent = "SPEAKING";
      } else if (!voiceSettings.enabled) {
        $("conn-voice-state").textContent = "MUTED";
      } else if (voiceCapabilities && voiceCapabilities.session_sapi5_only) {
        $("conn-voice-state").textContent = "SAPI5 LOCAL";
      } else {
        $("conn-voice-state").textContent = voiceSettings.online_tts_enabled ? "EDGE-TTS READY" : "SAPI5 LOCAL";
      }
    }
    if (voiceSpeaking && liveTalkActive) {
      startBargeInMicMonitor();
    } else {
      stopBargeInMicMonitor();
    }
  }

  function b64ToBlobUrl(b64, mimeType) {
    var bin = atob(b64);
    var len = bin.length;
    var bytes = new Uint8Array(len);
    for (var i = 0; i < len; i++) {
      bytes[i] = bin.charCodeAt(i);
    }
    var blob = new Blob([bytes], { type: mimeType || "audio/mpeg" });
    return URL.createObjectURL(blob);
  }

  function cleanupAudioPlayback() {
    if (currentAudio) {
      try {
        currentAudio.pause();
        currentAudio.onended = null;
        currentAudio.onerror = null;
        currentAudio.removeAttribute("src");
      } catch (_e) {}
      currentAudio = null;
    }
    if (currentAudioUrl) {
      try {
        URL.revokeObjectURL(currentAudioUrl);
      } catch (_e) {}
      currentAudioUrl = null;
    }
  }

  function abortVoicePlayback(notifyBackend) {
    ttsSessionGen += 1;
    ttsQueue = [];
    cleanupAudioPlayback();
    setBargeInState(false);
    if (!notifyBackend) return;
    if (ws && ws.readyState === WebSocket.OPEN) {
      try {
        ws.send(JSON.stringify({ type: "barge_in" }));
        return;
      } catch (_e) {}
    }
    fetch("/api/voice/barge-in", {
      method: "POST",
      credentials: "same-origin"
    }).catch(function () {});
  }

  function scheduleLiveResume() {
    clearTimeout(liveResumeTimer);
    if (!liveTalkActive) return;
    liveResumeTimer = setTimeout(function () {
      if (liveTalkActive && !voiceSpeaking && !isThinking) {
        startVoiceCapture(true);
      }
    }, 380);
  }

  function playNextTTSChunk() {
    if (currentAudio || !ttsQueue.length) {
      if (!ttsQueue.length && !currentAudio) {
        setBargeInState(false);
        if (liveTalkActive && !isThinking) scheduleLiveResume();
      }
      return;
    }
    var nextItem = ttsQueue.shift();
    if (!nextItem || nextItem.clientGen !== ttsSessionGen) {
      playNextTTSChunk();
      return;
    }
    try {
      var url = b64ToBlobUrl(nextItem.audio_b64, nextItem.mime_type);
      var audio = sharedAudioEl || new Audio();
      audio.muted = false;
      audio.src = url;
      audio.volume = Math.max(0, Math.min(1, Number(voiceSettings.volume) || 1.0));
      currentAudio = audio;
      currentAudioUrl = url;
      setBargeInState(true);
      if ($("conn-voice-state")) {
        $("conn-voice-state").textContent = "SPEAKING (" + String(nextItem.engine || "tts").toUpperCase() + ")";
      }
      audio.onended = function () {
        cleanupAudioPlayback();
        playNextTTSChunk();
      };
      audio.onerror = function () {
        cleanupAudioPlayback();
        playNextTTSChunk();
      };
      var playPromise = audio.play();
      if (playPromise && typeof playPromise.catch === "function") {
        playPromise.catch(function (err) {
          logEvent("TTS playback blocked: " + (err && err.name ? err.name : "error"));
          if ($("voice-status-line")) {
            $("voice-status-line").textContent = "Boss, audio playback blocked — page par click karke dubara try karo.";
          }
          cleanupAudioPlayback();
          playNextTTSChunk();
        });
      }
    } catch (_e) {
      cleanupAudioPlayback();
      playNextTTSChunk();
    }
  }

  function handleIncomingTTSChunk(chunk) {
    if (!chunk) return;
    if (chunk.notice) {
      logEvent(chunk.notice);
      if ($("voice-status-line")) $("voice-status-line").textContent = chunk.notice;
      setCaption(chunk.notice);
    }
    if (!chunk.ok || !chunk.audio_b64 || !voiceSettings.enabled) {
      if (!voiceSpeaking && !ttsQueue.length && liveTalkActive && !isThinking) {
        scheduleLiveResume();
      }
      return;
    }
    ttsQueue.push({
      clientGen: ttsSessionGen,
      engine: chunk.engine,
      mime_type: chunk.mime_type,
      audio_b64: chunk.audio_b64
    });
    playNextTTSChunk();
  }

  async function speakReplyText(text) {
    if (!voiceSettings.enabled) return;
    var clean = String(text || "").trim();
    if (!clean) return;
    abortVoicePlayback(false);
    var genSnapshot = ttsSessionGen;

    if (ws && ws.readyState === WebSocket.OPEN) {
      try {
        ws.send(JSON.stringify({ type: "speak", text: clean }));
        return;
      } catch (_e) {}
    }

    try {
      var res = await fetch("/api/voice/tts", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: clean, sentence_stream: true })
      });
      if (!res.ok || genSnapshot !== ttsSessionGen) return;
      var data = await res.json();
      if (data.notice) {
        logEvent(data.notice);
        if ($("voice-status-line")) $("voice-status-line").textContent = data.notice;
      }
      if (Array.isArray(data.chunks)) {
        data.chunks.forEach(function (chunk) {
          if (genSnapshot === ttsSessionGen) handleIncomingTTSChunk(chunk);
        });
      }
    } catch (_e) {}
  }

  async function refreshVoiceStatus() {
    try {
      var res = await fetch("/api/voice/status", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      voiceCapabilities = data;
      voiceSettings = {
        enabled: Boolean(data.enabled),
        online_tts_enabled: Boolean(data.online_tts_enabled),
        wake_word_enabled: Boolean(data.wake_word_enabled),
        continuous_mode: Boolean(data.continuous_mode),
        rate: Number(data.rate) || 1.0,
        pitch: Number(data.pitch) || 1.0,
        volume: typeof data.volume === "number" ? data.volume : 1.0
      };
      if ($("set-voice-toggle")) $("set-voice-toggle").checked = voiceSettings.enabled;
      if ($("set-online-tts-toggle")) $("set-online-tts-toggle").checked = voiceSettings.online_tts_enabled;
      if ($("set-wake-toggle")) $("set-wake-toggle").checked = voiceSettings.wake_word_enabled;
      if ($("set-continuous-toggle")) $("set-continuous-toggle").checked = voiceSettings.continuous_mode;
      if ($("set-voice-rate")) $("set-voice-rate").value = String(voiceSettings.rate);
      if ($("set-voice-pitch")) $("set-voice-pitch").value = String(voiceSettings.pitch);
      if ($("set-voice-volume")) $("set-voice-volume").value = String(voiceSettings.volume);
      if ($("set-voice-rate-val")) $("set-voice-rate-val").textContent = voiceSettings.rate.toFixed(1) + "x";
      if ($("set-voice-pitch-val")) $("set-voice-pitch-val").textContent = voiceSettings.pitch.toFixed(1) + "x";
      if ($("set-voice-volume-val")) $("set-voice-volume-val").textContent = Math.round(voiceSettings.volume * 100) + "%";

      if ($("voice-status-line")) {
        var voskState = data.hindi_vosk_ready ? "Vosk Hindi ready" : "Vosk model not downloaded";
        var micState = data.microphone && data.microphone.available ? "Mic OK" : "No Mic";
        var sapiNote = data.sapi5_fallback_note ? " | " + data.sapi5_fallback_note : "";
        $("voice-status-line").textContent =
          "TTS: " + String(data.tts_active_engine || "sapi5").toUpperCase() + " | " + voskState + " | " + micState + sapiNote;
      }
      if (voiceSettings.continuous_mode && !liveTalkActive) {
        setLiveTalkMode(true, false);
      }
      setBargeInState(voiceSpeaking);
    } catch (_e) {}
  }

  async function saveVoiceSettings() {
    var contChecked = $("set-continuous-toggle")
      ? Boolean($("set-continuous-toggle").checked)
      : voiceSettings.continuous_mode;
    var payload = {
      enabled: $("set-voice-toggle") ? Boolean($("set-voice-toggle").checked) : voiceSettings.enabled,
      online_tts_enabled: $("set-online-tts-toggle") ? Boolean($("set-online-tts-toggle").checked) : voiceSettings.online_tts_enabled,
      wake_word_enabled: $("set-wake-toggle") ? Boolean($("set-wake-toggle").checked) : voiceSettings.wake_word_enabled,
      continuous_mode: contChecked,
      rate: $("set-voice-rate") ? Number($("set-voice-rate").value) : voiceSettings.rate,
      pitch: $("set-voice-pitch") ? Number($("set-voice-pitch").value) : voiceSettings.pitch,
      volume: $("set-voice-volume") ? Number($("set-voice-volume").value) : voiceSettings.volume
    };
    try {
      var res = await fetch("/api/voice/settings", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      if (res.ok) {
        if ($("settings-msg")) $("settings-msg").textContent = I18N.voiceSaved || "Boss, voice settings save ho gayi.";
        await refreshVoiceStatus();
        if (contChecked !== liveTalkActive) setLiveTalkMode(contChecked, false);
      }
    } catch (_e) {}
  }

  async function runOfflineSTT(btn, input) {
    if (btn) btn.textContent = "VOSK...";
    setCaption(I18N.voiceListeningLabel || "Sun raha hoon (offline Vosk)...");
    try {
      var res = await fetch("/api/voice/stt", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          duration_seconds: 5.5,
          language: ($("set-language") && $("set-language").value) || null
        })
      });
      var data = await res.json();
      if (data.notice) setCaption(data.notice);
      if (data.engine === "vosk-missing" || data.engine === "mic-unavailable") {
        var canWebSpeech = Boolean(global.SpeechRecognition || global.webkitSpeechRecognition) && navigator.onLine;
        if (liveTalkActive && canWebSpeech && data.engine === "vosk-missing") {
          scheduleLiveResume();
        } else if (liveTalkActive) {
          setLiveTalkMode(false, false);
        }
        return;
      }
      if (data.ok && data.transcript) {
        if (input) input.value = data.transcript;
        sendCommand(data.transcript);
      } else if (liveTalkActive && !voiceSpeaking && !isThinking) {
        scheduleLiveResume();
      }
    } catch (_e) {
      setCaption(I18N.voicePendingNotice || "Boss, text input use karo.");
      if (liveTalkActive) setLiveTalkMode(false, false);
    } finally {
      if (btn) btn.textContent = (I18N.voiceBtnLabel || "Mic").toUpperCase();
    }
  }

  var bargeMonitorStream = null;
  var bargeMonitorCtx = null;
  var bargeMonitorTimer = null;

  function stopBargeInMicMonitor() {
    if (bargeMonitorTimer) {
      clearInterval(bargeMonitorTimer);
      bargeMonitorTimer = null;
    }
    if (bargeMonitorStream) {
      try {
        bargeMonitorStream.getTracks().forEach(function (t) { t.stop(); });
      } catch (_e) {}
      bargeMonitorStream = null;
    }
    if (bargeMonitorCtx) {
      try { bargeMonitorCtx.close(); } catch (_e) {}
      bargeMonitorCtx = null;
    }
  }

  function startBargeInMicMonitor() {
    if (!liveTalkActive || !voiceSpeaking || bargeMonitorTimer) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return;
    var AudioCtx = global.AudioContext || global.webkitAudioContext;
    if (!AudioCtx) return;

    navigator.mediaDevices
      .getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } })
      .then(function (stream) {
        if (!liveTalkActive || !voiceSpeaking) {
          stream.getTracks().forEach(function (t) { t.stop(); });
          return;
        }
        bargeMonitorStream = stream;
        var ctx = new AudioCtx();
        bargeMonitorCtx = ctx;
        var src = ctx.createMediaStreamSource(stream);
        var analyser = ctx.createAnalyser();
        analyser.fftSize = 512;
        src.connect(analyser);
        var buf = new Uint8Array(analyser.fftSize);
        var loudHits = 0;

        bargeMonitorTimer = setInterval(function () {
          if (!liveTalkActive || !voiceSpeaking) {
            stopBargeInMicMonitor();
            return;
          }
          analyser.getByteTimeDomainData(buf);
          var sumSq = 0;
          for (var i = 0; i < buf.length; i++) {
            var v = (buf[i] - 128) / 128;
            sumSq += v * v;
          }
          var rms = Math.sqrt(sumSq / buf.length);
          if (rms > 0.085) {
            loudHits += 1;
            if (loudHits >= 3) {
              stopBargeInMicMonitor();
              logEvent("Voice barge-in detected");
              abortVoicePlayback(true);
              startVoiceCapture(true);
            }
          } else {
            loudHits = 0;
          }
        }, 70);
      })
      .catch(function () {});
  }

  function setLiveTalkMode(enable, persist) {
    liveTalkActive = Boolean(enable);
    voiceSettings.continuous_mode = liveTalkActive;
    clearTimeout(liveResumeTimer);
    if ($("set-continuous-toggle")) $("set-continuous-toggle").checked = liveTalkActive;
    var liveBtn = $("btn-live-talk");
    if (liveBtn) {
      liveBtn.setAttribute("aria-pressed", String(liveTalkActive));
      liveBtn.textContent = liveTalkActive ? "LIVE TALK: ON" : "LIVE TALK: OFF";
    }
    if ($("cmd-channel-badge")) {
      $("cmd-channel-badge").textContent = liveTalkActive ? "LIVE AGENT" : "READY";
    }
    if (persist !== false) {
      fetch("/api/voice/settings", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ continuous_mode: liveTalkActive })
      }).catch(function () {});
    }
    if (!liveTalkActive) {
      stopBargeInMicMonitor();
      if (activeSpeechRec) {
        try { activeSpeechRec.abort(); } catch (_e) {}
        activeSpeechRec = null;
      }
      if ($("btn-voice-input")) {
        $("btn-voice-input").textContent = (I18N.voiceBtnLabel || "Mic").toUpperCase();
      }
      setCoreThinking(isThinking);
      return;
    }
    unlockBrowserAudio();
    logEvent("Live Agent conversation mode enabled");
    setCaption("Boss, Live Agent active hai — main sun raha hoon, boliye...");
    if (!voiceSpeaking && !isThinking) {
      startVoiceCapture(true);
    }
  }

  function startVoiceCapture(fromLiveLoop) {
    var btn = $("btn-voice-input");
    var input = $("cmd-input");
    if (voiceSpeaking) {
      abortVoicePlayback(true);
    }
    var langVal = ($("set-language") && $("set-language").value) || "hinglish";
    if (langVal === "urdu" && (!voiceCapabilities || !voiceCapabilities.urdu_voice_ready)) {
      setCaption(I18N.voiceUrduNotice || "Boss, Urdu voice ke liye model install nahi hai. Urdu text input use karo.");
      if (liveTalkActive) setLiveTalkMode(false);
      return;
    }
    if (activeSpeechRec) {
      try { activeSpeechRec.abort(); } catch (_e) {}
      activeSpeechRec = null;
    }
    var SpeechRec = global.SpeechRecognition || global.webkitSpeechRecognition;
    if (!SpeechRec || !navigator.onLine || consecutiveEmptyWebSpeech >= 3) {
      consecutiveEmptyWebSpeech = 0;
      runOfflineSTT(btn, input);
      return;
    }
    try {
      var rec = new SpeechRec();
      activeSpeechRec = rec;
      rec.lang = langVal === "english" ? "en-IN" : "hi-IN";
      rec.interimResults = true;
      rec.maxAlternatives = 1;
      if (btn) btn.textContent = "LISTENING";
      var gotFinal = false;
      var lastInterim = "";
      rec.onresult = function (evt) {
        var finalTxt = "";
        var interimTxt = "";
        for (var i = evt.resultIndex || 0; i < evt.results.length; i++) {
          var piece = evt.results[i] && evt.results[i][0] ? String(evt.results[i][0].transcript || "") : "";
          if (evt.results[i].isFinal) finalTxt += piece;
          else interimTxt += piece;
        }
        if (interimTxt.trim()) {
          lastInterim = interimTxt.trim();
          if (input) input.value = lastInterim;
          setCaption("Sun raha hoon: " + lastInterim);
        }
        if (finalTxt.trim()) {
          gotFinal = true;
          consecutiveEmptyWebSpeech = 0;
          var clean = finalTxt.trim();
          if (input) input.value = clean;
          sendCommand(clean);
        }
      };
      rec.onerror = function (evt) {
        activeSpeechRec = null;
        if (evt && evt.error === "no-speech" && liveTalkActive) {
          scheduleLiveResume();
          return;
        }
        consecutiveEmptyWebSpeech += 1;
        runOfflineSTT(btn, input);
      };
      rec.onend = function () {
        activeSpeechRec = null;
        if (btn) btn.textContent = (I18N.voiceBtnLabel || "Mic").toUpperCase();
        if (!gotFinal && lastInterim) {
          gotFinal = true;
          consecutiveEmptyWebSpeech = 0;
          if (input) input.value = lastInterim;
          sendCommand(lastInterim);
          return;
        }
        if (!gotFinal) {
          consecutiveEmptyWebSpeech += 1;
          if (consecutiveEmptyWebSpeech >= 3) {
            setCaption("Boss, Web Speech 3 baar khali raha — offline Vosk try kar raha hoon.");
            runOfflineSTT(btn, input);
          } else if (fromLiveLoop && liveTalkActive && !voiceSpeaking && !isThinking) {
            scheduleLiveResume();
          }
        }
      };
      rec.start();
    } catch (_e) {
      activeSpeechRec = null;
      if (btn) btn.textContent = (I18N.voiceBtnLabel || "Mic").toUpperCase();
      runOfflineSTT(btn, input);
    }
  }

  function initVoiceInputButton() {
    var btn = $("btn-voice-input");
    var liveBtn = $("btn-live-talk");
    var bargeBtn = $("btn-barge-in");
    if (bargeBtn) {
      bargeBtn.addEventListener("click", function () {
        abortVoicePlayback(true);
        logEvent("Voice playback aborted (barge-in)");
        if (liveTalkActive) scheduleLiveResume();
      });
    }
    if (liveBtn) {
      liveBtn.addEventListener("click", function () {
        setLiveTalkMode(!liveTalkActive);
      });
    }
    if (!btn) return;
    btn.addEventListener("click", function () {
      startVoiceCapture(false);
    });
  }

  async function loadChatHistory() {
    try {
      var res = await fetch("/api/chat/history?limit=10", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      if (data.ok && Array.isArray(data.turns)) {
        data.turns.forEach(function (t) {
          appendChat(t.role === "user" ? "user" : "shadow", t.content || "", {
            provider: "history"
          });
        });
      }
    } catch (_e) {}
  }

  function initUI() {
    if ($("nodes")) {
      for (var i = 0; i < 36; i++) {
        $("nodes").appendChild(document.createElement("i"));
      }
    }

    document.querySelectorAll("nav button[data-tab]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var t = btn.getAttribute("data-tab");
        switchTab(t);
        logEvent((moduleCatalog[t] ? moduleCatalog[t].title : t) + " module selected");
      });
    });

    document.querySelectorAll("[data-mode-btn]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        setMode(btn.getAttribute("data-mode-btn"));
      });
    });

    var examplesContainer = $("examples-list");
    if (examplesContainer && Array.isArray(I18N.examples)) {
      I18N.examples.forEach(function (sample) {
        var chip = document.createElement("button");
        chip.type = "button";
        chip.className = "example-chip";
        chip.textContent = sample;
        chip.addEventListener("click", function () {
          if ($("cmd-input")) $("cmd-input").value = sample;
          sendCommand(sample);
        });
        examplesContainer.appendChild(chip);
      });
    }

    var form = $("cmd-form");
    var input = $("cmd-input");
    if (form && input) {
      form.addEventListener("submit", function (evt) {
        evt.preventDefault();
        var text = input.value;
        input.value = "";
        sendCommand(text);
      });
    }

    if ($("btn-hide-hud")) {
      $("btn-hide-hud").addEventListener("click", function () {
        setHudVisibility(true);
        setCaption((I18N.phaseNotice && I18N.phaseNotice.hudHidden) || "Boss, HUD hide kar diya.");
      });
    }
    if ($("hud-restore-pill")) {
      $("hud-restore-pill").addEventListener("click", function () {
        setHudVisibility(false);
        setCaption((I18N.phaseNotice && I18N.phaseNotice.hudShown) || "Boss, SHADOW haazir hai!");
      });
    }
    if ($("btn-exit-shadow")) $("btn-exit-shadow").addEventListener("click", triggerSelfShutdown);

    if ($("task-resume-dismiss")) {
      $("task-resume-dismiss").addEventListener("click", function () {
        if ($("task-resume-banner")) $("task-resume-banner").classList.add("hidden");
      });
    }
    if ($("task-resume-cancel")) {
      $("task-resume-cancel").addEventListener("click", async function () {
        if (!activeTaskId) return;
        await fetch("/api/tasks/" + encodeURIComponent(activeTaskId) + "/cancel", {
          method: "POST",
          credentials: "same-origin"
        });
        if ($("task-resume-banner")) $("task-resume-banner").classList.add("hidden");
        setCaption("Boss, active task cancel kar diya aur tmp files clean ho gayi.");
      });
    }

    if ($("sec-refresh-btn")) $("sec-refresh-btn").addEventListener("click", refreshSecurityStatus);

    if ($("key-rotate-form")) {
      $("key-rotate-form").addEventListener("submit", async function (evt) {
        evt.preventDefault();
        var prov = ($("key-rotate-provider") && $("key-rotate-provider").value) || "gemini";
        var keyInp = $("key-rotate-input");
        var newKey = keyInp ? keyInp.value : "";
        if (keyInp) keyInp.value = "";
        if ($("key-rotate-msg")) $("key-rotate-msg").textContent = "Live-validating key...";
        try {
          var res = await fetch("/api/keys/rotate", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ provider: prov, new_key: newKey })
          });
          var data = await res.json();
          if ($("key-rotate-msg")) $("key-rotate-msg").textContent = data.message || data.detail || "Done.";
          refreshSecurityStatus();
        } catch (_e) {
          if ($("key-rotate-msg")) $("key-rotate-msg").textContent = "Key rotation failed.";
        }
      });
    }

    if ($("evo-refresh-btn")) $("evo-refresh-btn").addEventListener("click", refreshEvolutionStatus);
    if ($("evo-approve-btn")) {
      $("evo-approve-btn").addEventListener("click", async function () {
        if (!activeStageId) {
          setCaption("Boss, koi pending staged rebuild nahi hai.");
          return;
        }
        var res = await fetch("/api/evolution/approve", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ stage_id: activeStageId, level3_approved: true })
        });
        var data = await res.json();
        setCaption(data.note || data.detail || "Promotion triggered.");
        refreshEvolutionStatus();
      });
    }
    if ($("evo-reject-btn")) {
      $("evo-reject-btn").addEventListener("click", async function () {
        if (!activeStageId) return;
        await fetch("/api/evolution/reject", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ stage_id: activeStageId, level3_approved: false })
        });
        setCaption("Boss, staged rebuild reject kar diya.");
        refreshEvolutionStatus();
      });
    }

    if ($("btn-save-language")) {
      $("btn-save-language").addEventListener("click", async function () {
        var lang = ($("set-language") && $("set-language").value) || "hinglish";
        var res = await fetch("/api/mode", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ language: lang })
        });
        if (res.ok && $("settings-msg")) {
          $("settings-msg").textContent =
            lang === "urdu"
              ? (I18N.voiceUrduNotice || "Boss, Urdu voice ke liye model install nahi hai. Urdu text input use karo.")
              : (I18N.phaseNotice && I18N.phaseNotice.settingsSaved) || "Boss, settings saved.";
        }
        refreshVoiceStatus();
      });
    }

    if ($("btn-save-voice")) {
      $("btn-save-voice").addEventListener("click", saveVoiceSettings);
    }

    [
      ["set-voice-rate", "set-voice-rate-val", "x", 1],
      ["set-voice-pitch", "set-voice-pitch-val", "x", 1],
      ["set-voice-volume", "set-voice-volume-val", "%", 100]
    ].forEach(function (cfg) {
      var slider = $(cfg[0]);
      var label = $(cfg[1]);
      if (slider && label) {
        slider.addEventListener("input", function () {
          var v = Number(slider.value);
          label.textContent = cfg[3] === 100 ? Math.round(v * 100) + "%" : v.toFixed(1) + "x";
        });
      }
    });

    if ($("btn-purge-memory")) {
      $("btn-purge-memory").addEventListener("click", async function () {
        var res = await fetch("/api/memory/clear", {
          method: "POST",
          credentials: "same-origin"
        });
        var data = await res.json();
        if ($("settings-privacy-msg")) {
          $("settings-privacy-msg").textContent =
            data.reply || (I18N.phaseNotice && I18N.phaseNotice.memoryPurged) || "Memory purged.";
        }
      });
    }

    if ($("btn-storage-refresh")) $("btn-storage-refresh").addEventListener("click", refreshStorageStatus);
    if ($("btn-cleanup-safe")) {
      $("btn-cleanup-safe").addEventListener("click", function () { runStorageCleanup("all"); });
    }
    if ($("btn-cleanup-backups")) {
      $("btn-cleanup-backups").addEventListener("click", function () { runStorageCleanup("backups"); });
    }
    if ($("btn-cleanup-screenshots")) {
      $("btn-cleanup-screenshots").addEventListener("click", function () { runStorageCleanup("screenshots"); });
    }
    if ($("btn-cleanup-wipe")) $("btn-cleanup-wipe").addEventListener("click", runLevel3Wipe);

    if ($("btn-skill-install")) {
      $("btn-skill-install").addEventListener("click", installSkillFromPanel);
    }
    if ($("btn-skill-refresh")) {
      $("btn-skill-refresh").addEventListener("click", refreshSkillsStatus);
    }

    initVoiceInputButton();

    document.addEventListener("keydown", function (evt) {
      if (evt.ctrlKey && evt.code === "Space") {
        evt.preventDefault();
        if (hudHidden) setHudVisibility(false);
        if (input) input.focus();
      } else if (evt.key === "Escape") {
        if (input) {
          input.value = "";
          input.blur();
        }
      } else if (evt.ctrlKey && evt.shiftKey && evt.key.toUpperCase() === "H") {
        evt.preventDefault();
        setHudVisibility(!hudHidden);
        setCaption(I18N.phaseNotice ? I18N.phaseNotice.hudHidden : "HUD toggled.");
      }
    });
  }

  function renderStorageBars(usage) {
    var box = $("storage-bars-box");
    var summaryEl = $("storage-summary-line");
    if (!usage) return;
    if (summaryEl) {
      summaryEl.textContent =
        (usage.total_human || "0 B") +
        " / " +
        (usage.total_cap_human || "5.00 GB") +
        " (" +
        (usage.usage_percent || 0) +
        "%)";
    }
    if (!box) return;
    box.innerHTML = "";
    var totalBase = Math.max(1, Number(usage.total_cap_bytes) || 1);
    var cats = usage.by_category || {};
    var catsHuman = usage.by_category_human || {};
    var rows = [
      ["SHADOW Total", Number(usage.total_bytes) || 0, usage.total_human || "0 B"],
      ["Database", Number(cats.db) || 0, catsHuman.db || "0 B"],
      ["Logs", Number(cats.logs) || 0, catsHuman.logs || "0 B"],
      ["Backups", Number(cats.backups) || 0, catsHuman.backups || "0 B"],
      ["Skills", Number(cats.skills) || 0, catsHuman.skills || "0 B"],
      ["Screenshots", Number(cats.screenshots) || 0, catsHuman.screenshots || "0 B"],
      ["Temp (.tmp)", Number(cats.temp) || 0, catsHuman.temp || "0 B"],
      ["Cache", Number(cats.cache) || 0, catsHuman.cache || "0 B"]
    ];
    rows.forEach(function (entry) {
      var wrap = document.createElement("div");
      wrap.className = "instrument";
      wrap.style.margin = "2px 0";
      var row = document.createElement("div");
      row.className = "row";
      var labelSpan = document.createElement("span");
      labelSpan.textContent = entry[0];
      var valB = document.createElement("b");
      valB.textContent = entry[2];
      row.appendChild(labelSpan);
      row.appendChild(valB);
      var track = document.createElement("div");
      track.className = "track";
      var bar = document.createElement("i");
      var pct = Math.min(100, Math.max(entry[1] > 0 ? 2 : 0, Math.round((entry[1] / totalBase) * 100)));
      bar.style.width = pct + "%";
      if (usage.blocked_non_essential && entry[0] === "SHADOW Total") {
        bar.style.background = "var(--danger)";
      } else if (usage.warn && entry[0] === "SHADOW Total") {
        bar.style.background = "var(--amber)";
      }
      track.appendChild(bar);
      wrap.appendChild(row);
      wrap.appendChild(track);
      box.appendChild(wrap);
    });
    var ollamaLine = document.createElement("p");
    ollamaLine.className = "sub";
    ollamaLine.style.margin = "4px 0 0";
    ollamaLine.textContent = "Ollama Model Cache (read-only): " + (usage.ollama_cache_human || "0 B");
    box.appendChild(ollamaLine);
  }

  async function refreshStorageStatus() {
    try {
      var res = await fetch("/api/storage", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      if (data.usage) renderStorageBars(data.usage);
      if (data.caps && data.caps.warn && data.caps.warning_message) {
        showBanner(data.caps.warning_message, "storage");
      } else {
        hideBanner("storage");
      }
    } catch (_e) {}
  }

  async function runStorageCleanup(target) {
    if ($("storage-action-msg")) $("storage-action-msg").textContent = "Cleanup chal raha hai...";
    try {
      var res = await fetch("/api/cleanup", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target: target || "all" })
      });
      var data = await res.json();
      if (data.usage) renderStorageBars(data.usage);
      if ($("storage-action-msg")) {
        var r = data.result || {};
        $("storage-action-msg").textContent =
          "Cleanup complete: " + (r.items_removed || 0) + " items removed (" + (r.freed_human || (r.freed_bytes || 0) + " B") + " freed).";
      }
      refreshStorageStatus();
    } catch (_e) {
      if ($("storage-action-msg")) $("storage-action-msg").textContent = "Cleanup failed.";
    }
  }

  async function runLevel3Wipe() {
    var inp = $("wipe-confirm-input");
    var txt = inp ? inp.value.trim() : "";
    if (txt !== "CONFIRM WIPE") {
      if ($("storage-action-msg")) {
        $("storage-action-msg").textContent = "Boss, exact 'CONFIRM WIPE' type karo Level 3 wipe ke liye.";
      }
      return;
    }
    try {
      var res = await fetch("/api/cleanup/wipe", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmation: txt, level3_approved: true })
      });
      var data = await res.json();
      if (inp) inp.value = "";
      if (!res.ok) {
        if ($("storage-action-msg")) $("storage-action-msg").textContent = data.detail || "Wipe rejected.";
        return;
      }
      if (data.usage) renderStorageBars(data.usage);
      if ($("storage-action-msg")) {
        $("storage-action-msg").textContent =
          "Boss, Level 3 wipe complete (" + ((data.result && data.result.freed_human) || "done") + "). Ledger, active tasks aur skills safe hain.";
      }
      refreshStorageStatus();
    } catch (_e) {
      if ($("storage-action-msg")) $("storage-action-msg").textContent = "Level 3 wipe request failed.";
    }
  }

  document.addEventListener("pointerdown", unlockBrowserAudio, { once: true });
  document.addEventListener("keydown", unlockBrowserAudio, { once: true });
  document.addEventListener("DOMContentLoaded", function () {
    applyI18nStrings();
    checkBrowserSupport();
    updateClock();
    setInterval(updateClock, 1000);
    setCaption(I18N.greeting || "Boss, SHADOW Spatial Console online hai.");
    initUI();
    initSpatialCanvas();
    logEvent("Spatial Intelligence Console initialized");
    refreshStatus();
    refreshAIStatus();
    refreshSecurityStatus();
    refreshEvolutionStatus();
    refreshSkillsStatus();
    refreshRecoverableTasks();
    refreshVoiceStatus();
    refreshStorageStatus();
    loadChatHistory();
    connectWebSocket();
    telemetryTimer = setInterval(refreshStatus, 3000);
  });
})(window);
