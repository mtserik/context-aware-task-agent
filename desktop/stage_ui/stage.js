/**
 * Maeve Stage Visual 2D — Cliente WebView2 (pywebview hoje, 100% compatível com Tauri v2).
 *
 * - Conecta via WebSocket loopback (`?ws=ws://127.0.0.1:<port>`).
 * - Renderiza avatar 2D multi-expressão com respiração, piscar natural,
 *   lip-sync em 3 níveis guiado pelo RMS da voz e aberração cromática noir reativa.
 * - Renderiza cards HUD com Markdown + LaTeX (KaTeX) e ações de confirmação.
 */

const STATE_LABELS = {
  offline: "OFFLINE",
  idle: "MAEVE",
  listening: "OUVINDO",
  vision_capture: "VISÃO",
  thinking: "PENSANDO",
  speaking: "FALANDO",
  confirm_pending: "CONFIRMAR",
  error: "ERRO",
};

const STATE_ACCENTS = {
  offline: "#64748b",
  idle: "#2dd4bf",
  listening: "#10b981",
  vision_capture: "#f59e0b",
  thinking: "#a78bfa",
  speaking: "#22d3ee",
  confirm_pending: "#fb923c",
  error: "#f87171",
};

const appState = {
  state: "offline",
  rms: 0,
  targetRms: 0,
  text: "",
  subtitle: "Maeve",
  confirmId: null,
  pinned: false,
  mouseOverCard: false,
  hideTimer: null,
  ws: null,
  blinkUntil: 0,
  nextBlinkAt: performance.now() + 3200,
};

// Elementos DOM
const stageRoot = document.getElementById("stage-root");
const hudCard = document.getElementById("hud-card");
const hudSubtitle = document.getElementById("hud-subtitle");
const hudBody = document.getElementById("hud-body");
const hudThumbWrap = document.getElementById("hud-thumb-wrap");
const hudThumb = document.getElementById("hud-thumb");
const confirmBar = document.getElementById("confirm-bar");
const stateBadge = document.getElementById("state-badge");
const canvas = document.getElementById("avatar-canvas");
const ctx = canvas.getContext("2d");

const settingsPopover = document.getElementById("settings-popover");
const chkHandsFree = document.getElementById("chk-hands-free");
const chkBargeIn = document.getElementById("chk-barge-in");
const chkMute = document.getElementById("chk-mute");
const selMic = document.getElementById("sel-mic");
const btnPin = document.getElementById("btn-pin");

// ---- Sprites 2D da Maeve ----
const SPRITE_KEYS = ["neutral", "blink", "talk_mid", "talk_open", "thinking"];
const sprites = {};

function loadSprites() {
  for (const key of SPRITE_KEYS) {
    const img = new Image();
    img.onload = () => {
      sprites[key] = img;
    };
    img.src = `assets/maeve_${key}.png`;
  }
}

// ---- WebSocket Loopback ----
function getWsUrl() {
  const params = new URLSearchParams(window.location.search);
  return params.get("ws") || "ws://127.0.0.1:8765";
}

function sendAction(payload) {
  if (appState.ws && appState.ws.readyState === WebSocket.OPEN) {
    appState.ws.send(JSON.stringify(payload));
  }
}

function connectBridge() {
  const url = getWsUrl();
  window.__maeveLog?.("WS_CONNECTING: " + url);
  let ws;
  try {
    ws = new WebSocket(url);
  } catch (err) {
    window.__maeveLog?.("WS_CTOR_ERR: " + String(err));
    setTimeout(connectBridge, 1500);
    return;
  }
  appState.ws = ws;

  ws.onopen = () => {
    window.__maeveLog?.("WS_OPEN");
    setVisualState("idle");
  };

  ws.onmessage = (ev) => {
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }
    if (msg.type === "init") {
      applyInit(msg);
    } else if (msg.type === "stage_event") {
      applyStageEvent(msg);
    }
  };

  ws.onclose = () => {
    setVisualState("offline");
    setTimeout(connectBridge, 1500);
  };

  ws.onerror = () => {
    try { ws.close(); } catch {}
  };
}

function applyInit(msg) {
  if (msg.state) setVisualState(msg.state);
  if (typeof msg.hands_free === "boolean") chkHandsFree.checked = msg.hands_free;
  if (typeof msg.voice_barge_in === "boolean") chkBargeIn.checked = msg.voice_barge_in;
  if (typeof msg.muted === "boolean") chkMute.checked = msg.muted;

  if (Array.isArray(msg.input_devices)) {
    selMic.innerHTML = "";
    for (const item of msg.input_devices) {
      const [devId, devName] = item;
      const opt = document.createElement("option");
      opt.value = devId === null || devId === undefined ? "__default__" : String(devId);
      opt.textContent = String(devName).slice(0, 42);
      selMic.appendChild(opt);
    }
    selMic.value =
      msg.current_input_device === null || msg.current_input_device === undefined
        ? "__default__"
        : String(msg.current_input_device);
  }
}

function setVisualState(st) {
  const prev = appState.state;
  appState.state = st;
  stageRoot.className = `state-${st}`;
  stateBadge.textContent = STATE_LABELS[st] || st.toUpperCase();
  if (prev !== st && st !== "speaking") {
    appState.targetRms = 0;
  }
}

function clearHideTimer() {
  if (appState.hideTimer) {
    clearTimeout(appState.hideTimer);
    appState.hideTimer = null;
  }
}

function isTauriRuntime() {
  return Boolean(window.__TAURI__ && window.__TAURI__.core);
}

function syncWindowExpansion() {
  const expanded =
    !hudCard.classList.contains("hidden") ||
    !settingsPopover.classList.contains("hidden");
  try {
    if (isTauriRuntime()) {
      window.__TAURI__.core.invoke("set_expanded", { expanded }).catch(() => {});
    } else {
      window.pywebview?.api?.set_expanded(expanded);
    }
  } catch {}
}

function scheduleAutoHide(ms = 24000) {
  clearHideTimer();
  if (appState.pinned || appState.confirmId) return;
  appState.hideTimer = setTimeout(() => {
    if (appState.mouseOverCard || appState.pinned || appState.confirmId) {
      scheduleAutoHide(5000);
      return;
    }
    if (appState.state === "idle") {
      hudCard.classList.add("hidden");
      syncWindowExpansion();
    }
  }, ms);
}

function renderRichMarkdown(text) {
  const raw = (text || "").trim();
  if (!raw) {
    hudBody.innerHTML = "";
    return;
  }
  if (window.marked) {
    hudBody.innerHTML = window.marked.parse(raw, { breaks: true, gfm: true });
  } else {
    hudBody.textContent = raw;
  }

  // Renderiza fórmulas LaTeX ($inline$ e $$bloco$$) via KaTeX
  if (window.renderMathInElement) {
    try {
      window.renderMathInElement(hudBody, {
        delimiters: [
          { left: "$$", right: "$$", display: true },
          { left: "$", right: "$", display: false },
          { left: "\\(", right: "\\)", display: false },
          { left: "\\[", right: "\\]", display: true },
        ],
        throwOnError: false,
      });
    } catch {}
  }

  // Botão "Copiar" em blocos de código
  hudBody.querySelectorAll("pre").forEach((pre) => {
    const btn = document.createElement("button");
    btn.className = "copy-code-btn";
    btn.type = "button";
    btn.textContent = "Copiar";
    btn.onclick = () => {
      const code = pre.querySelector("code")?.textContent || pre.textContent;
      navigator.clipboard?.writeText(code);
      btn.textContent = "Copiado!";
      setTimeout(() => (btn.textContent = "Copiar"), 1400);
    };
    pre.appendChild(btn);
  });

  hudBody.scrollTop = hudBody.scrollHeight;
}

function showCard(subtitle, text, autoHideMs = 0) {
  clearHideTimer();
  hudSubtitle.textContent = subtitle || "Maeve";
  appState.text = text || "";
  renderRichMarkdown(appState.text);
  hudCard.classList.remove("hidden");
  syncWindowExpansion();
  if (autoHideMs > 0) scheduleAutoHide(autoHideMs);
}

function applyStageEvent(ev) {
  if (typeof ev.rms === "number") {
    appState.targetRms = ev.rms;
  }
  if (ev.state) {
    setVisualState(ev.state);
  }
  if (ev.clear_thumbnail) {
    hudThumbWrap.classList.add("hidden");
    hudThumb.src = "";
  }
  if (ev.vision_thumbnail_b64) {
    hudThumb.src = ev.vision_thumbnail_b64;
    hudThumbWrap.classList.remove("hidden");
    hudCard.classList.remove("hidden");
  }
  if (ev.confirm_id) {
    appState.confirmId = ev.confirm_id;
    confirmBar.classList.remove("hidden");
    showCard("Confirmação necessária", ev.confirm_prompt || "Confirmar ação?", 0);
    return;
  }
  if (ev.text !== undefined) {
    const hide = appState.state === "idle" || appState.state === "error" ? 24000 : 0;
    showCard(ev.subtitle || "Maeve", ev.text, hide);
  } else if (ev.subtitle !== undefined) {
    if (appState.state === "idle") {
      if (appState.text && !appState.confirmId) {
        hudSubtitle.textContent = ev.subtitle;
        scheduleAutoHide(24000);
      } else if (!appState.confirmId && !appState.pinned) {
        hudCard.classList.add("hidden");
        syncWindowExpansion();
      }
    } else {
      const keepText =
        appState.state === "speaking" || appState.state === "listening" ? appState.text : "";
      showCard(ev.subtitle, keepText, 0);
    }
  }
}

// ---- Animação 60 FPS do Avatar 2D ----
function pickActiveSprite(now) {
  const neutral = sprites.neutral;
  if (!neutral) return null;

  // Lip-sync 3 níveis quando falando
  if (appState.state === "speaking") {
    if (appState.rms > 0.26 && sprites.talk_open) return sprites.talk_open;
    if (appState.rms > 0.08 && sprites.talk_mid) return sprites.talk_mid;
  }

  // Piscar natural (a cada 3.2s - 6.4s por ~130ms)
  if (now >= appState.nextBlinkAt) {
    appState.blinkUntil = now + 135;
    appState.nextBlinkAt = now + 3000 + Math.random() * 3400;
  }
  if (now < appState.blinkUntil && sprites.blink) {
    return sprites.blink;
  }

  if ((appState.state === "thinking" || appState.state === "vision_capture") && sprites.thinking) {
    return sprites.thinking;
  }
  return neutral;
}

function drawAvatarLoop(now) {
  const w = canvas.width;
  const h = canvas.height;
  ctx.clearRect(0, 0, w, h);

  // Suavização de RMS
  appState.rms = appState.rms * 0.62 + appState.targetRms * 0.38;
  const t = now * 0.001;
  const accent = STATE_ACCENTS[appState.state] || "#2dd4bf";

  // 1. Visualizador circular sutil atrás da personagem (referência ao wallpaper)
  const cx = w / 2;
  const cy = h * 0.56;
  const baseRadius = 92 + Math.sin(t * 1.8) * 2.5 + appState.rms * 14;

  ctx.save();
  ctx.strokeStyle = accent;
  ctx.globalAlpha = appState.state === "speaking" || appState.state === "listening" ? 0.52 : 0.24;
  ctx.lineWidth = 1.6;
  ctx.beginPath();
  ctx.arc(cx, cy, baseRadius, 0, Math.PI * 2);
  ctx.stroke();

  if (appState.state === "thinking") {
    ctx.globalAlpha = 0.78;
    ctx.lineWidth = 2.6;
    const startAng = (t * 2.6) % (Math.PI * 2);
    ctx.beginPath();
    ctx.arc(cx, cy, baseRadius + 6, startAng, startAng + Math.PI * 0.65);
    ctx.stroke();
  }
  ctx.restore();

  // 2. Renderização da Sprite 2D com respiração, balanço sutil e aberração cromática reativa
  const img = pickActiveSprite(now);
  if (img) {
    const breathY = Math.sin(t * 2.1) * 2.4;
    const breathScale = 1.0 + Math.sin(t * 2.1) * 0.008 + appState.rms * 0.014;
    const swayAngle = Math.sin(t * 1.15) * 0.014;

    const drawSize = Math.min(w, h) * 0.96 * breathScale;
    const dx = (w - drawSize) / 2;
    const dy = h - drawSize + 10 + breathY;

    // Aberração cromática noir (ciano/vermelho) reativa à voz
    const chromaShift =
      appState.state === "speaking"
        ? Math.min(5.0, appState.rms * 9.0)
        : appState.state === "listening"
          ? 1.4
          : 0.6;

    ctx.save();
    ctx.translate(cx, h);
    ctx.rotate(swayAngle);
    ctx.translate(-cx, -h);

    if (chromaShift > 0.8) {
      ctx.save();
      ctx.globalAlpha = 0.22;
      ctx.filter = "drop-shadow(-2px 0 0 rgba(34,211,238,0.85)) drop-shadow(2px 0 0 rgba(244,63,94,0.75))";
      ctx.drawImage(img, dx - chromaShift * 0.35, dy, drawSize, drawSize);
      ctx.restore();
    }

    ctx.drawImage(img, dx, dy, drawSize, drawSize);
    ctx.restore();
  } else {
    // Fallback elegante enquanto assets carregam
    ctx.save();
    ctx.fillStyle = accent;
    ctx.globalAlpha = 0.8;
    ctx.beginPath();
    ctx.arc(cx, cy, 34 + appState.rms * 16, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  // 3. Barrinhas sutis de áudio na base quando falando ou ouvindo
  if (appState.state === "speaking" || appState.state === "listening") {
    const bars = 13;
    const barW = 3;
    const gap = 5;
    const totalW = bars * barW + (bars - 1) * gap;
    const startX = (w - totalW) / 2;
    const baseY = h - 30;
    ctx.save();
    ctx.fillStyle = accent;
    ctx.globalAlpha = 0.82;
    for (let i = 0; i < bars; i++) {
      const dist = Math.abs(i - Math.floor(bars / 2)) / 6;
      const wave = Math.abs(Math.sin(t * 9 + i * 0.7));
      const bh = Math.max(3, (6 + appState.rms * 28) * (1 - dist * 0.55) * (0.45 + wave * 0.55));
      ctx.fillRect(startX + i * (barW + gap), baseY - bh, barW, bh);
    }
    ctx.restore();
  }

  requestAnimationFrame(drawAvatarLoop);
}

// ---- Arrastar Janela (Avatar inteiro ou cabeçalho do card) + Clique para Falar ----
const dragState = {
  active: false,
  moved: false,
  startScreenX: 0,
  startScreenY: 0,
  winStartX: 0,
  winStartY: 0,
  clickTriggersOrb: false,
};

async function beginWindowDrag(e, clickTriggersOrb = false) {
  if (e.button !== 0) return;
  dragState.active = true;
  dragState.moved = false;
  dragState.startScreenX = e.screenX;
  dragState.startScreenY = e.screenY;
  dragState.clickTriggersOrb = clickTriggersOrb;
  if (!isTauriRuntime()) {
    try {
      const pos = await window.pywebview?.api?.get_position();
      if (pos) {
        dragState.winStartX = pos.x;
        dragState.winStartY = pos.y;
      }
    } catch {}
  }
}

window.addEventListener("mousemove", (e) => {
  if (!dragState.active) return;
  const dx = e.screenX - dragState.startScreenX;
  const dy = e.screenY - dragState.startScreenY;
  if (!dragState.moved && Math.hypot(dx, dy) > 5) {
    dragState.moved = true;
    if (isTauriRuntime()) {
      // Arraste nativo Win32 (144Hz, multi-monitor DPI-aware) via Tauri v2
      dragState.active = false;
      try {
        window.__TAURI__.window.getCurrentWindow().startDragging().then(() => {
          window.__TAURI__.core.invoke("save_position").catch(() => {});
        }).catch(() => {});
      } catch {}
      return;
    }
  }
  if (dragState.moved && !isTauriRuntime()) {
    try {
      window.pywebview?.api?.move_to(
        Math.round(dragState.winStartX + dx),
        Math.round(dragState.winStartY + dy)
      );
    } catch {}
  }
});

window.addEventListener("mouseup", () => {
  if (!dragState.active) return;
  const wasMoved = dragState.moved;
  const shouldTrigger = dragState.clickTriggersOrb;
  dragState.active = false;
  dragState.moved = false;
  if (wasMoved) {
    try {
      if (isTauriRuntime()) {
        window.__TAURI__.core.invoke("save_position").catch(() => {});
      } else {
        window.pywebview?.api?.save_position();
      }
    } catch {}
  } else if (shouldTrigger) {
    sendAction({ type: "orb_click" });
  }
});

// ---- Interações da UI ----
document.getElementById("avatar-frame").addEventListener("mousedown", (e) => {
  beginWindowDrag(e, true);
});

document.querySelector(".hud-header").addEventListener("mousedown", (e) => {
  if (e.target.closest("button")) return;
  beginWindowDrag(e, false);
});

document.getElementById("btn-mic").addEventListener("click", () => sendAction({ type: "orb_click" }));
document.getElementById("btn-stop").addEventListener("click", () => sendAction({ type: "interrupt" }));
document.getElementById("btn-screen").addEventListener("click", () => sendAction({ type: "capture_screen" }));
document.getElementById("btn-webcam").addEventListener("click", () => sendAction({ type: "capture_webcam" }));

document.getElementById("btn-settings").addEventListener("click", (e) => {
  e.stopPropagation();
  settingsPopover.classList.toggle("hidden");
  syncWindowExpansion();
});

document.addEventListener("click", (e) => {
  if (!settingsPopover.classList.contains("hidden") && !settingsPopover.contains(e.target)) {
    settingsPopover.classList.add("hidden");
    syncWindowExpansion();
  }
});

chkHandsFree.addEventListener("change", () => sendAction({ type: "toggle_hands_free" }));
chkBargeIn.addEventListener("change", () => sendAction({ type: "toggle_voice_barge_in" }));
chkMute.addEventListener("change", () => sendAction({ type: "toggle_mute" }));
selMic.addEventListener("change", () => {
  const v = selMic.value === "__default__" ? null : Number(selMic.value);
  sendAction({ type: "select_input_device", device_id: v });
});

document.getElementById("btn-quit").addEventListener("click", () => {
  sendAction({ type: "quit" });
  try {
    if (isTauriRuntime()) {
      window.__TAURI__.core.invoke("quit_app").catch(() => {});
    } else {
      window.pywebview?.api?.close_app();
    }
  } catch {}
});

btnPin.addEventListener("click", () => {
  appState.pinned = !appState.pinned;
  btnPin.classList.toggle("active", appState.pinned);
  if (appState.pinned) clearHideTimer();
});

document.getElementById("btn-close-card").addEventListener("click", () => {
  if (!appState.confirmId) {
    appState.pinned = false;
    btnPin.classList.remove("active");
    hudCard.classList.add("hidden");
    syncWindowExpansion();
  }
});

hudCard.addEventListener("mouseenter", () => (appState.mouseOverCard = true));
hudCard.addEventListener("mouseleave", () => (appState.mouseOverCard = false));

document.getElementById("btn-confirm-yes").addEventListener("click", () => {
  if (!appState.confirmId) return;
  const cid = appState.confirmId;
  appState.confirmId = null;
  confirmBar.classList.add("hidden");
  sendAction({ type: "confirm_decision", confirm_id: cid, approved: true });
});

document.getElementById("btn-confirm-no").addEventListener("click", () => {
  if (!appState.confirmId) return;
  const cid = appState.confirmId;
  appState.confirmId = null;
  confirmBar.classList.add("hidden");
  sendAction({ type: "confirm_decision", confirm_id: cid, approved: false });
});

document.getElementById("quick-input-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const inp = document.getElementById("quick-input");
  const txt = inp.value.trim();
  if (!txt) return;
  inp.value = "";
  sendAction({ type: "submit_text", text: txt });
});

// Boot imediato (antes de qualquer listener opcional do Tauri)
loadSprites();
connectBridge();
requestAnimationFrame(drawAvatarLoop);

// Eventos vindos da Bandeja do Sistema (System Tray) do Tauri v2
try {
  if (isTauriRuntime() && window.__TAURI__.event && typeof window.__TAURI__.event.listen === "function") {
    const p = window.__TAURI__.event.listen("tray_action", (ev) => {
      const actionType = String(ev.payload || "").trim();
      if (actionType) {
        sendAction({ type: actionType });
      }
    });
    if (p && typeof p.catch === "function") p.catch(() => {});
  }
} catch {}
