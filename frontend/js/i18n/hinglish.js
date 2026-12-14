(function (global) {
  "use strict";

  global.SHADOW_I18N = {
    appTitle: "SHADOW",
    appSubtitle: "SPATIAL INTELLIGENCE CONSOLE",
    greeting: "Boss, SHADOW Spatial Console online hai. Command bhejo ya niche examples try karo.",
    win10Banner:
      "Boss, Windows 10 22H2 legacy mode mein chal raha hai. Security updates limited hain — Windows 11 upgrade ya valid ESU/LTSC servicing recommended.",
    ollamaMissing:
      "Boss, Ollama available nahi hai — text-only mode.",
    browserWarn:
      "Boss, best experience ke liye Chrome 120+ ya Edge 120+ desktop browser use karo.",
    wsConnecting: "WS: Connecting...",
    wsConnected: "WS: Connected",
    wsDisconnected: "WS: Reconnecting...",
    wsUnauthorized: "Boss, session auth fail hui — page reload karo.",
    wsStopped: "SHADOW Stopped",
    cmdPlaceholder: "Boss, command likho ya mic dabao (Ctrl+Space to focus, Esc to clear)...",
    sendLabel: "Bhejo",
    voiceBtnLabel: "Mic",
    voiceListeningLabel: "Sun raha hoon...",
    voicePendingNotice: "Boss, offline voice (Vosk/SAPI5) active hai — mic ya text use karo.",
    voiceMicMissing: "Mic nahi mila — text input use karo.",
    voiceUrduNotice: "Boss, Urdu voice ke liye model install nahi hai. Urdu text input use karo.",
    voiceEdgeFallback: "Boss, internet voice available nahi hai, abhi local voice use kar raha hoon.",
    voiceSaved: "Boss, voice settings save ho gayi.",
    copyLabel: "Copy",
    copiedLabel: "Copied!",
    fastPathBadge: "fast-path",
    chainModeLabel: "CHAIN MODE",
    swarmModeLabel: "SWARM MODE",
    rendererLabel: "2D CANVAS SPHERE • ZERO CDN",
    fallbackSubtitle: "STATIC CONSOLE FALLBACK (NO CANVAS)",
    taskResumeBanner: "Boss, pichla task active/paused mila — resume ya cancel kar sakte ho:",
    resumeDismiss: "Dismiss",
    tabs: {
      home: "Home",
      chat: "Chat",
      pc: "PC Monitor",
      ai: "AI Monitor",
      security: "Security & Keys",
      evolution: "Evolution & System",
      settings: "Settings"
    },
    examples: [
      "Boss, PC stats dikhao",
      "Notepad kholo",
      "Aaj ka status kya hai?",
      "Offline mode check karo"
    ],
    labels: {
      liveCaptions: "Live Captions",
      executionMode: "Execution Mode",
      taskProgress: "Task Progress",
      activeProvider: "Active Provider",
      firstRunExamples: "First-Run Commands",
      cpuUsage: "CPU Usage",
      ramUsage: "Memory (RAM)",
      diskSpace: "Disk Space",
      batteryStatus: "Battery",
      activeWindow: "Active Window",
      serverUptime: "Server Uptime",
      providerHealth: "Provider Health & Budgets",
      swarmDag: "Swarm DAG & Switch History",
      tamperLedger: "Tamper-Evident Hash Chain",
      dpapiKeys: "Windows Credential Manager (DPAPI) — API Key Rotation",
      screenRecordWarn: "Boss, is window ka screen recording band kar do.",
      cloudHistory: "Cloud Upload Authorization History (SHA-256 Only)",
      stagedEvolution: "Staged Self-Evolution (NOT Atomic)",
      bugProposals: "Proactive Bug Proposals",
      diffViewer: "Staged Unified Diff Viewer",
      languageVoice: "Language & Voice Controls",
      desktopPrivacy: "Monitor, Budgets & Privacy"
    },
    phaseNotice: {
      aiMonitor: "Boss, AI providers, failover, aur token budget active hain.",
      security: "Boss, tamper-evident hash chain aur DPAPI key rotation active hain.",
      evolution: "Boss, staged self-evolution aur rollback controls active hain.",
      settingsSaved: "Boss, settings update ho gayi.",
      hudHidden: "Boss, HUD hide kar diya hai (backend chal raha hai). Wapas laane ke liye 'open shadow' ya Ctrl+Shift+H use karo.",
      hudShown: "Boss, SHADOW haazir hai!",
      shadowShutdown: "Boss, SHADOW khud ko cleanly band kar raha hai (baaki koi PC app ya task band nahi hoga).",
      memoryPurged: "Boss, aapki memory clear kar di gayi hai (audit ledger safe hai).",
      settingsBackendNotice: "Language, Voice (TTS/rate/pitch/volume), Wake Word, Monitor selection, aur Memory Purge sab live wired hain."
    }
  };
})(window);
