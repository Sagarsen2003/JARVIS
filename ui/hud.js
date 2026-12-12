/* ==========================================================================
   J.A.R.V.I.S. // HUD Frontend Bridge, Waveform Visualizer & Reactive State
   ========================================================================== */

(() => {
  let bridge = null;
  let currentMode = "deck";
  let currentState = "STANDBY";
  let currentSpectrum = new Array(32).fill(0.04);
  let targetSpectrum = new Array(32).fill(0.04);
  let currentRms = 0.0;
  let micMuted = false;

  const el = (id) => document.getElementById(id);

  // --------------------------------------------------------------------------
  // Clock & Live Uptime
  // --------------------------------------------------------------------------
  function tickClock() {
    const now = new Date();
    const h = String(now.getHours()).padStart(2, "0");
    const m = String(now.getMinutes()).padStart(2, "0");
    const s = String(now.getSeconds()).padStart(2, "0");
    const clock = el("hud-clock");
    if (clock) clock.textContent = `${h}:${m}:${s}`;
  }
  setInterval(tickClock, 1000);
  tickClock();

  // --------------------------------------------------------------------------
  // Telemetry Update Handler
  // --------------------------------------------------------------------------
  function applyTelemetry(data) {
    if (!data) return;

    // CPU
    if (data.cpu) {
      el("cpu-pct").innerHTML = `${data.cpu.percent.toFixed(1)}<span class="unit">%</span>`;
      el("cpu-ghz").textContent = `${data.cpu.ghz.toFixed(2)} GHz`;
      el("cpu-cores").textContent = `${data.cpu.cores} CORES`;
      const cpuBar = el("cpu-bar");
      cpuBar.style.width = `${Math.min(100, data.cpu.percent)}%`;
      cpuBar.classList.toggle("warn", data.cpu.percent >= 85);
    }

    // GPU
    if (data.gpu) {
      if (data.gpu.available) {
        el("gpu-pct").innerHTML = `${data.gpu.load_pct.toFixed(1)}<span class="unit">%</span>`;
        el("gpu-vram").textContent = `${data.gpu.vram_used_gb.toFixed(1)} / ${data.gpu.vram_total_gb.toFixed(1)} GB`;
        el("gpu-name").textContent = data.gpu.name || "GPU";
        el("gpu-status-label").textContent = data.gpu.driver || "CUDA // ACTIVE";
        const gpuBar = el("gpu-bar");
        gpuBar.style.width = `${Math.min(100, data.gpu.load_pct)}%`;
        gpuBar.classList.toggle("warn", data.gpu.load_pct >= 88);
      } else {
        el("gpu-pct").innerHTML = `iGPU<span class="unit"></span>`;
        el("gpu-vram").textContent = data.gpu.vram_text || "SHARED VRAM";
        el("gpu-name").textContent = data.gpu.name || "INTEGRATED";
        el("gpu-status-label").textContent = "FALLBACK // INTEGRATED";
        el("gpu-bar").style.width = "12%";
      }
    }

    // MEMORY
    if (data.memory) {
      el("mem-pct").innerHTML = `${data.memory.percent.toFixed(1)}<span class="unit">%</span>`;
      el("mem-gb").textContent = `${data.memory.used_gb.toFixed(1)} / ${data.memory.total_gb.toFixed(1)} GB`;
      el("mem-avail").textContent = `${data.memory.avail_gb.toFixed(1)} GB FREE`;
      const memBar = el("mem-bar");
      memBar.style.width = `${Math.min(100, data.memory.percent)}%`;
      memBar.classList.toggle("warn", data.memory.percent >= 85);
      el("mem-status-label").textContent = data.memory.percent >= 85 ? "PRESSURE HIGH" : "NOMINAL";
    }

    // STORAGE
    if (data.storage) {
      el("storage-pct").innerHTML = `${data.storage.percent.toFixed(1)}<span class="unit">%</span>`;
      el("storage-gb").textContent = `${data.storage.used_gb.toFixed(0)} / ${data.storage.total_gb.toFixed(0)} GB`;
      el("storage-drive").textContent = data.storage.label || "LOCAL DISKS";
      el("storage-bar").style.width = `${Math.min(100, data.storage.percent)}%`;
      el("storage-read").textContent = `R: ${data.storage.read_mbs.toFixed(1)} MB/s`;
      el("storage-write").textContent = `W: ${data.storage.write_mbs.toFixed(1)} MB/s`;
    }

    // NETWORK
    if (data.network) {
      el("net-down").innerHTML = `${data.network.down_mbs.toFixed(2)} <small>MB/s</small>`;
      el("net-up").innerHTML = `${data.network.up_mbs.toFixed(2)} <small>MB/s</small>`;
      const netBadge = el("net-status");
      const connected = Boolean(data.network.connected);
      netBadge.textContent = connected ? "CONNECTED" : "OFFLINE";
      netBadge.classList.toggle("badge-connected", connected);
      netBadge.classList.toggle("badge-disconnected", !connected);
      el("net-iface").textContent = (data.network.interface || "AUTO").toUpperCase();
      el("net-ip").textContent = data.network.ip || "LOCAL LINK";

      const segs = el("net-segments").querySelectorAll(".seg");
      const level = data.network.signal_bars ?? (connected ? 6 : 0);
      segs.forEach((seg, idx) => seg.classList.toggle("active", idx < level));
    }

    // THERMALS
    if (data.thermals) {
      const cpuT = data.thermals.cpu_c;
      const gpuT = data.thermals.gpu_c;
      const fanRpm = data.thermals.fan_rpm;

      el("temp-cpu").textContent = cpuT !== null && cpuT !== undefined ? `${cpuT.toFixed(0)} °C` : "RESTRICTED";
      el("temp-gpu").textContent = gpuT !== null && gpuT !== undefined ? `${gpuT.toFixed(0)} °C` : "N/A";
      el("fan-rpm").textContent = fanRpm !== null && fanRpm !== undefined ? `FAN: ${fanRpm} RPM` : "FAN: RESTRICTED";

      const maxTemp = Math.max(cpuT || 0, gpuT || 0) || 40;
      const clamped = Math.max(20, Math.min(100, maxTemp));
      const pct = ((clamped - 20) / 80) * 100;
      el("thermal-bar").style.width = `${pct.toFixed(1)}%`;
      el("thermal-marker").style.left = `${pct.toFixed(1)}%`;
      el("thermal-status").textContent = maxTemp >= 85 ? "ELEVATED" : "NOMINAL";
    }

    // FOOTER
    if (data.battery) {
      el("foot-battery").textContent = data.battery.label;
    }
    if (data.uptime) {
      el("foot-uptime").textContent = data.uptime;
    }
    if (data.processes !== undefined) {
      el("foot-procs").textContent = `${data.processes} ACTIVE`;
    }
    if (data.active_window) {
      el("active-window-label").textContent = `ACTIVE FOCUS: ${data.active_window}`;
    }
  }

  // --------------------------------------------------------------------------
  // State / Status / Chips / Safety Handler
  // --------------------------------------------------------------------------
  function applyState(payload) {
    if (!payload) return;

    if (payload.state) {
      currentState = String(payload.state).toUpperCase();
      document.body.classList.remove(
        "state-standby",
        "state-listening",
        "state-thinking",
        "state-speaking",
        "state-advising",
        "state-confirm"
      );
      const clsMap = {
        "STANDBY": "state-standby",
        "VOICE ONLY": "state-standby",
        "LISTENING": "state-listening",
        "THINKING": "state-thinking",
        "THINKING...": "state-thinking",
        "SPEAKING": "state-speaking",
        "ADVISING": "state-advising",
        "CONFIRM": "state-confirm",
        "CONFIRMATION REQUIRED": "state-confirm"
      };
      document.body.classList.add(clsMap[currentState] || "state-standby");
      el("core-state-label").textContent = currentState;
      el("orb-state-label").textContent = currentState;
      el("header-status-text").textContent = payload.header_status || (currentState === "STANDBY" ? "VOICE ONLY" : currentState);
    }

    if (payload.transcript !== undefined && payload.transcript !== null) {
      el("core-transcript").textContent = payload.transcript;
    }

    if (payload.ticker !== undefined && payload.ticker !== null) {
      el("foot-ticker").textContent = payload.ticker;
    }

    if (payload.task_progress) {
      const task = payload.task_progress;
      const steps = task.steps || [];
      const done = steps.filter(step => step.status === "completed").length;
      const panel = el("task-progress");
      if (panel.dataset.taskId !== task.id) panel.open = true;
      panel.dataset.taskId = task.id;
      panel.hidden = false;
      el("task-progress-label").textContent = `Major task · ${String(task.status).replace(/_/g, " ")} · ${done}/${steps.length} steps`;
      const list = el("task-progress-steps");
      list.replaceChildren();
      for (const step of steps) {
        const item = document.createElement("li");
        item.textContent = `${step.status === "completed" ? "✓" : step.status === "running" ? "›" : "·"} ${step.title}`;
        item.dataset.status = step.status;
        item.title = step.evidence || step.status;
        list.appendChild(item);
      }
    }

    if (payload.mic_active !== undefined) {
      micMuted = !payload.mic_active;
      el("io-mic-text").textContent = payload.mic_active ? "INPUT ACTIVE" : "INPUT MUTED";
      el("io-mic-badge").classList.toggle("inactive", !payload.mic_active);
      el("btn-mic-toggle").classList.toggle("muted", !payload.mic_active);
      el("btn-mic-label").textContent = payload.mic_active ? "MIC" : "MUTED";
    }

    if (payload.voice_ready !== undefined) {
      el("io-voice-text").textContent = payload.voice_label || (payload.voice_ready ? "VOICE READY" : "EDGE TTS");
      el("io-voice-badge").classList.toggle("inactive", !payload.voice_ready);
    }

    if (payload.wake_required !== undefined) {
      el("btn-wake-label").textContent = payload.wake_required ? "WAKE: JARVIS" : "DIRECT VOICE";
      el("btn-wake-mode").classList.toggle("muted", Boolean(payload.wake_required));
    }
  }

  function applySuggestions(chips) {
    if (!Array.isArray(chips) || chips.length === 0) return;
    const container = el("advisor-chips");
    container.innerHTML = "";
    chips.slice(0, 3).forEach((chip) => {
      const btn = document.createElement("button");
      btn.className = "chip-pill" + (chip.priority ? " priority" : "");
      btn.textContent = chip.label || chip.title || String(chip);
      const prompt = chip.prompt || chip.label || String(chip);
      btn.addEventListener("click", () => {
        if (bridge) bridge.triggerSuggestion(prompt);
      });
      container.appendChild(btn);
    });
  }

  function applySafetyPrompt(data) {
    const banner = el("safety-banner");
    if (!data || !data.active) {
      banner.classList.add("hidden");
      return;
    }
    el("safety-detail").textContent = "Yes or no?";
    banner.classList.remove("hidden");
  }

  function applyAudioSpectrum(data) {
    if (!data) return;
    if (Array.isArray(data.bands) && data.bands.length > 0) {
      targetSpectrum = data.bands.slice(0, 32);
    }
    if (typeof data.rms === "number") {
      currentRms = data.rms;
    }
  }

  function applyMode(mode) {
    currentMode = mode === "orb" ? "orb" : "deck";
    const deck = el("deck-shell");
    const orb = el("orb-shell");
    if (currentMode === "orb") {
      document.body.classList.remove("mode-deck");
      document.body.classList.add("mode-orb");
      deck.classList.add("hidden");
      orb.classList.remove("hidden");
    } else {
      document.body.classList.remove("mode-orb");
      document.body.classList.add("mode-deck");
      orb.classList.add("hidden");
      deck.classList.remove("hidden");
    }
  }

  // --------------------------------------------------------------------------
  // Audio visualizer: 30 FPS when active, 15 FPS when idle.
  // --------------------------------------------------------------------------
  let lastWaveformAt = 0;
  function renderWaveform(timeMs) {
    const active = currentState === "SPEAKING" || currentState === "LISTENING";
    if (document.hidden || timeMs - lastWaveformAt < 1000 / (active ? 30 : 15)) {
      requestAnimationFrame(renderWaveform);
      return;
    }
    lastWaveformAt = timeMs;
    const canvasId = currentMode === "orb" ? "orb-waveform-canvas" : "waveform-canvas";
    const canvas = el(canvasId);
    if (canvas) {
      const ctx = canvas.getContext("2d");
      const w = canvas.width;
      const h = canvas.height;
      ctx.clearRect(0, 0, w, h);

      const isConfirm = document.body.classList.contains("state-confirm");
      const isSpeaking = currentState === "SPEAKING";
      const isListening = currentState === "LISTENING";
      const isThinking = currentState.startsWith("THINKING");

      const baseColor = isConfirm ? "#FF5522" : (isThinking ? "#FF9900" : "#00F0FF");
      const midY = h / 2;

      // Center baseline
      ctx.strokeStyle = isConfirm ? "rgba(255,85,34,0.35)" : "rgba(0,240,255,0.28)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(0, midY);
      ctx.lineTo(w, midY);
      ctx.stroke();

      const barsHalf = 28;
      const totalBars = barsHalf * 2;
      const barStep = w / totalBars;
      const barWidth = Math.max(2, barStep * 0.56);

      ctx.fillStyle = baseColor;
      ctx.shadowColor = baseColor;
      ctx.shadowBlur = isSpeaking || isListening ? 10 : 5;

      const t = timeMs * 0.004;
      for (let i = 0; i < barsHalf; i++) {
        const specIdx = Math.min(targetSpectrum.length - 1, Math.floor((i / barsHalf) * targetSpectrum.length));
        currentSpectrum[specIdx] += (targetSpectrum[specIdx] - currentSpectrum[specIdx]) * 0.35;

        let energy = currentSpectrum[specIdx];
        if (!isSpeaking && !isListening) {
          // Subtle holographic idle wave
          const wave = 0.05 + 0.04 * Math.sin(t + i * 0.45);
          energy = isThinking ? 0.14 + 0.12 * Math.abs(Math.sin(t * 2.4 + i * 0.5)) : wave;
        } else {
          // Boost responsiveness while keeping symmetric tapering toward edges
          const envelope = 1.0 - (i / barsHalf) * 0.35;
          energy = Math.max(0.05, Math.min(1.0, energy * envelope + currentRms * 0.3));
        }

        const amp = Math.max(2, energy * (midY - 4));
        const xRight = w / 2 + i * barStep + 1;
        const xLeft = w / 2 - (i + 1) * barStep + 1;

        ctx.fillRect(xRight, midY - amp, barWidth, amp * 2);
        ctx.fillRect(xLeft, midY - amp, barWidth, amp * 2);
      }

      // Decay target gently so audio stops cleanly
      for (let k = 0; k < targetSpectrum.length; k++) {
        targetSpectrum[k] *= 0.88;
      }
      currentRms *= 0.88;
    }

    requestAnimationFrame(renderWaveform);
  }
  requestAnimationFrame(renderWaveform);

  // --------------------------------------------------------------------------
  // Dragging & Interactive Controls
  // --------------------------------------------------------------------------
  document.addEventListener("mousedown", (evt) => {
    if (evt.button !== 0) return;
    if (evt.target.closest("button, input, form, .chip-pill, .safety-banner")) return;
    const handle = evt.target.closest("[data-drag-handle='true']");
    if (handle && bridge) {
      bridge.startDrag();
    }
  });

  function bindUI() {
    el("btn-toggle-orb").addEventListener("click", () => {
      if (bridge) bridge.toggleMode("orb");
    });
    el("btn-toggle-deck").addEventListener("click", () => {
      if (bridge) bridge.toggleMode("deck");
    });
    el("btn-minimize").addEventListener("click", () => {
      if (bridge) bridge.minimizeWindow();
    });
    el("btn-close").addEventListener("click", () => {
      if (bridge) bridge.closeWindow();
    });
    el("btn-mic-toggle").addEventListener("click", () => {
      if (bridge) bridge.toggleMic();
    });
    el("btn-wake-mode").addEventListener("click", () => {
      if (bridge) bridge.toggleWakeMode();
    });
    el("btn-listen-now").addEventListener("click", () => {
      if (bridge) bridge.triggerListen();
    });
    el("btn-orb-listen").addEventListener("click", () => {
      if (bridge) bridge.triggerListen();
    });
    el("btn-orb-mic").addEventListener("click", () => {
      if (bridge) bridge.toggleMic();
    });
    el("btn-stop-audio").addEventListener("click", () => {
      if (bridge) bridge.stopSpeaking();
    });
    el("btn-orb-stop").addEventListener("click", () => {
      if (bridge) bridge.stopSpeaking();
    });
    el("btn-safety-confirm").addEventListener("click", () => {
      if (bridge) bridge.resolveSafety(true);
    });
    el("btn-safety-cancel").addEventListener("click", () => {
      if (bridge) bridge.resolveSafety(false);
    });

    el("command-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const inp = el("command-input");
      const text = inp.value.trim();
      if (!text) return;
      inp.value = "";
      if (bridge) bridge.submitCommand(text);
    });

    // Delegate initial static chips before advisor pushes dynamic ones
    el("advisor-chips").querySelectorAll(".chip-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (bridge) bridge.triggerSuggestion(btn.dataset.prompt || btn.textContent);
      });
    });
  }

  // --------------------------------------------------------------------------
  // Connect QWebChannel (with safe readiness & retry guard)
  // --------------------------------------------------------------------------
  let bridgeInitialized = false;
  function initBridge(attempt = 0) {
    if (bridgeInitialized) return;
    if (typeof QWebChannel === "undefined" || !window.qt || !window.qt.webChannelTransport) {
      if (attempt < 40) {
        setTimeout(() => initBridge(attempt + 1), 100);
      }
      return;
    }
    bridgeInitialized = true;
    new QWebChannel(window.qt.webChannelTransport, (channel) => {
      bridge = channel.objects.hudBridge;
      bridge.telemetryUpdated.connect((jsonStr) => {
        try { applyTelemetry(JSON.parse(jsonStr)); } catch (_) {}
      });
      bridge.stateUpdated.connect((jsonStr) => {
        try { applyState(JSON.parse(jsonStr)); } catch (_) {}
      });
      bridge.spectrumUpdated.connect((jsonStr) => {
        try { applyAudioSpectrum(JSON.parse(jsonStr)); } catch (_) {}
      });
      bridge.suggestionsUpdated.connect((jsonStr) => {
        try { applySuggestions(JSON.parse(jsonStr)); } catch (_) {}
      });
      bridge.safetyPromptUpdated.connect((jsonStr) => {
        try { applySafetyPrompt(JSON.parse(jsonStr)); } catch (_) {}
      });
      bridge.modeChanged.connect((mode) => {
        applyMode(mode);
      });
      bridge.uiReady();
    });
  }

  function bootHud() {
    bindUI();
    initBridge();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootHud);
  } else {
    bootHud();
  }
})();
