import { state, getSpecSessions, isSideTabSession, listen } from "../core/state.js?v=76";
import { showBanner } from "../core/ui.js?v=76";
import { connectTerminal } from "../core/socket.js?v=76";
import { renderSpecGroups } from "./specs.js?v=76";
import { renderPhasesBar, updateLocateButton } from "./workflow.js?v=76";
import { renderTerminalTabs } from "./tabs.js?v=76";
import { reviewerProfile, renderReviewerTerminalTabs } from "./reviewer.js?v=76";
import { scheduleSync } from "./refresh.js?v=76";

function ensureTerminalResizeObserver() {
  if (state.termResizeObserver) return;
  const container = document.getElementById("xterm-container");
  if (!container) return;
  listen(window, "resize", scheduleFitTerminal);
  if (typeof ResizeObserver !== "undefined") {
    const ro = new ResizeObserver(() => {
      // Never refit while terminal is hidden offscreen (view-doc), or during layout transitions
      if (!state.showAgent) return;
      scheduleFitTerminal();
    });
    ro.observe(container);
    state.termResizeObserver = ro;
  }
}

export function estimateTerminalDims() {
  const container = document.getElementById("xterm-container");
  if (!container || container.clientWidth <= 0 || container.clientHeight <= 0) {
    return { cols: 120, rows: 32 };
  }
  // Matches fontSize: 15, lineHeight: 1.15, padding: 8px 10px
  const usableW = Math.max(200, container.clientWidth - 36);
  const usableH = Math.max(120, container.clientHeight - 20);
  const cols = Math.max(40, Math.min(300, Math.floor(usableW / 9)));
  const rows = Math.max(10, Math.min(120, Math.floor(usableH / 17.5)));
  return { cols, rows };
}

function resetHorizontalScroll(slot) {
  const container = document.getElementById("xterm-container");
  if (container && container.scrollLeft !== 0) container.scrollLeft = 0;
  if (slot) {
    if (slot.scrollLeft !== 0) slot.scrollLeft = 0;
    const xtermEl = slot.querySelector(".xterm");
    if (xtermEl && xtermEl.scrollLeft !== 0) xtermEl.scrollLeft = 0;
    const screenEl = slot.querySelector(".xterm-screen");
    if (screenEl && screenEl.scrollLeft !== 0) screenEl.scrollLeft = 0;
    const vpEl = slot.querySelector(".xterm-viewport");
    if (vpEl && vpEl.scrollLeft !== 0) vpEl.scrollLeft = 0;
  }
}

function terminalTheme() {
  const colors = getComputedStyle(document.documentElement);
  const read = key => colors.getPropertyValue("--" + key).trim();
  const theme = {
    background: read("terminal"),
    foreground: read("text-1"),
    cursor: read("accent"),
    cursorAccent: read("terminal"),
    selectionBackground: read("selection"),
    selectionForeground: read("text-1"),
  };
  const names = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"];
  const palette = read("ansi").split(/\s+/);
  names.forEach((name, i) => {
    theme[name] = palette[i];
    theme["bright" + name[0].toUpperCase() + name.slice(1)] = palette[i + 8];
  });
  return theme;
}

export function refreshTerminalThemes() {
  const theme = terminalTheme();
  for (const {term} of Object.values(state.termPool)) term.options.theme = theme;
}

function createTerminalEntry(sessionId) {
  ensureTerminalResizeObserver();
  const container = document.getElementById("xterm-container");
  const slot = document.createElement("div");
  slot.className = "xterm-slot";
  slot.dataset.sessionId = sessionId;
  container.appendChild(slot);

  const termOptions = {
    cursorBlink: true,
    cursorStyle: "bar",
    scrollback: 10000,
    fontSize: 15,
    lineHeight: 1.15,
    fontWeight: "400",
    fontWeightBold: "600",
    fontFamily: '"Cascadia Mono", "Cascadia Code", Consolas, "Microsoft YaHei UI", monospace',
    customGlyphs: true,
    // Native approval panels may retain an explicit light background after a theme change.
    minimumContrastRatio: 4.5,
    drawBoldTextInBrightColors: false,
    theme: terminalTheme(),
  };
  if (state.hostPlatform === "win32" || navigator.platform.toLowerCase().includes("win")) {
    termOptions.windowsPty = {
      backend: "conpty",
      buildNumber: state.windowsBuild || 22621,
    };
  }
  const term = new window.Terminal(termOptions);
  const fitAddon = new window.FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(slot);

  // Prevent browser/WebView2 IME auto-scroll from shifting xterm horizontally off the left edge
  slot.addEventListener(
    "scroll",
    () => resetHorizontalScroll(slot),
    true
  );
  if (term.textarea) {
    term.textarea.addEventListener("input", () => resetHorizontalScroll(slot));
    term.textarea.addEventListener("compositionupdate", () => resetHorizontalScroll(slot));
    term.textarea.addEventListener("compositionend", () => {
      resetHorizontalScroll(slot);
      requestAnimationFrame(() => resetHorizontalScroll(slot));
    });
  }

  const entry = {
    sessionId,
    slot,
    term,
    fitAddon,
    ws: null,
    lastSentCols: 0,
    lastSentRows: 0,
    lastSeq: 0,
    pendingInput: [],
    reconnectAttempts: 0,
    reconnectTimer: null,
    heartbeatTimer: null,
    awaitingPong: false,
    disposed: false,
    exited: false,
  };

  term.onData((data) => {
    resetHorizontalScroll(slot);
    entry.send(data);
  });

  function copyTextToClipboard(text) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).catch(() => fallbackCopyText(text));
    } else {
      fallbackCopyText(text);
    }
  }

  function fallbackCopyText(text) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
    } catch {}
    document.body.removeChild(ta);
    term.focus();
  }

  // Align copy/paste shortcuts with Windows Terminal:
  // - Ctrl+C copies when text is selected, otherwise sends SIGINT (\x03)
  // - Ctrl+V / Ctrl+Shift+V lets the browser fire native `paste` onto xterm's textarea (no permission prompt)
  // - Right-click pastes when nothing is selected, or copies active selection
  term.attachCustomKeyEventHandler((e) => {
    if (e.type !== "keydown") return true;
    const mod = e.ctrlKey || e.metaKey;
    const key = e.key.toLowerCase();

    if (mod && key === "c" && term.hasSelection()) {
      e.preventDefault();
      copyTextToClipboard(term.getSelection());
      term.clearSelection();
      return false;
    }

    if (mod && key === "v") {
      return false;
    }

    return true;
  });

  slot.addEventListener("contextmenu", (e) => {
    e.preventDefault();
    if (term.hasSelection()) {
      copyTextToClipboard(term.getSelection());
      term.clearSelection();
    } else if (navigator.clipboard && navigator.clipboard.readText) {
      navigator.clipboard.readText().then((text) => {
        if (text) term.paste(text);
      }).catch(() => {});
    }
  });

  connectTerminal(entry, {
    onOpen(reconnected) {
      if (reconnected) scheduleSync(true);
      if (state.activeSessionId === sessionId) {
        fitTerminal();
        if ((!reconnected || document.activeElement === document.body) && !document.querySelector(".modal:not(.hidden)")) term.focus();
      }
    },
    onMessage(msg) {
      if (msg.type === "output" && msg.data) {
        if (msg.reset) {
          term.reset();
        }
        if (typeof msg.seq === "number" && msg.seq > entry.lastSeq) {
          entry.lastSeq = msg.seq;
        }
        term.write(msg.data);
        resetHorizontalScroll(slot);
      } else if (msg.type === "status") {
        // Real-time deterministic status push from Claude Code hooks (works for main & side tabs)
        if (
          reviewerProfile.session &&
          reviewerProfile.session.session_id === sessionId
        ) {
          reviewerProfile.session.status = msg.status;
          reviewerProfile.session.active_tool = msg.active_tool || null;
          if (state.workspaceMode === "reviewer") {
            renderReviewerTerminalTabs();
          }
        }
        if (state.selectedSpec) {
          let matchedSelected = false;
          for (const s of getSpecSessions(state.selectedSpec)) {
            if (s.session_id === sessionId) {
              s.status = msg.status;
              s.active_tool = msg.active_tool || null;
              if (msg.claude_session_id) {
                s.claude_session_id = msg.claude_session_id;
                if (!isSideTabSession(s)) {
                  state.selectedSpec.claude_session_id = msg.claude_session_id;
                }
              }
              matchedSelected = true;
            }
          }
          if (state.selectedSpec.session && state.selectedSpec.session.session_id === sessionId) {
            state.selectedSpec.session.status = msg.status;
            state.selectedSpec.session.active_tool = msg.active_tool || null;
            if (msg.claude_session_id) {
              state.selectedSpec.session.claude_session_id = msg.claude_session_id;
              state.selectedSpec.claude_session_id = msg.claude_session_id;
            }
            matchedSelected = true;
          }
          if (matchedSelected) {
            renderTerminalTabs();
            renderPhasesBar(state.selectedSpec);
          }
        }
        // Sync sidebar aggregated status dot immediately without waiting for 5s poll
        let sidebarUpdated = false;
        for (const spItem of state.specs) {
          for (const s of getSpecSessions(spItem)) {
            if (s.session_id === sessionId) {
              s.status = msg.status;
              s.active_tool = msg.active_tool || null;
              sidebarUpdated = true;
            }
          }
          if (spItem.session && spItem.session.session_id === sessionId) {
            spItem.session.status = msg.status;
            sidebarUpdated = true;
          }
        }
        if (sidebarUpdated) {
          renderSpecGroups();
        }
        // When Claude returns to idle after a turn, refresh doc/phases immediately
        if (msg.status === "idle") {
          scheduleSync();
        }
      } else if (msg.type === "review") {
        const isCurrent =
          state.selectedSpec &&
          getSpecSessions(state.selectedSpec).some((s) => s.session_id === sessionId);
        const isGateBlocked =
          msg.status === "escalated" ||
          msg.status === "max_rounds" ||
          msg.status === "interrupted";
        if (isGateBlocked && msg.message) {
          const detail = msg.next_cmd
            ? `${msg.message} [NEXT_CMD: ${msg.next_cmd}]`
            : msg.message;
          term.write(`\r\n\x1b[33m[Spec Hub 门禁] ${detail}\x1b[0m\r\n`);
        }
        if (isCurrent) {
          if (msg.message) {
            const level =
              msg.status === "passed"
                ? "ok"
                : isGateBlocked
                  ? "warn"
                  : "info";
            showBanner(msg.message, level);
          }
          scheduleSync();
        }
      } else if (msg.type === "exit") {
        entry.exited = true;
        entry.clearTimers();
        term.write("\r\n\x1b[90m[会话已退出]\x1b[0m\r\n");
        if (
          reviewerProfile.session &&
          reviewerProfile.session.session_id === sessionId
        ) {
          reviewerProfile.session.status = "exited";
          reviewerProfile.session.active_tool = null;
          if (state.workspaceMode === "reviewer") {
            renderReviewerTerminalTabs();
          }
        }
        if (state.selectedSpec) {
          for (const s of getSpecSessions(state.selectedSpec)) {
            if (s.session_id === sessionId) {
              s.status = "exited";
              s.active_tool = null;
            }
          }
          if (state.selectedSpec.session && state.selectedSpec.session.session_id === sessionId) {
            state.selectedSpec.session.status = "exited";
          }
          renderTerminalTabs();
        }
        scheduleSync();
      }
    },
    onRaw(data) { term.write(data); },
    onGone() {
      term.write("\r\n\x1b[90m[会话已结束或已失效]\x1b[0m\r\n");
      scheduleSync();
    },
  });
  state.termPool[sessionId] = entry;
  return entry;
}

let fitTimer = null;
export function scheduleFitTerminal() {
  if (fitTimer) clearTimeout(fitTimer);
  fitTimer = setTimeout(() => {
    fitTimer = null;
    fitTerminal();
  }, 80);
}

export function fitTerminal() {
  if (!state.showAgent) return;
  const entry = state.activeSessionId ? state.termPool[state.activeSessionId] : null;
  if (!entry) return;
  const container = document.getElementById("xterm-container");
  if (!container || container.clientWidth <= 0 || container.clientHeight <= 0) return;
  try {
    const proposed = entry.fitAddon.proposeDimensions();
    if (!proposed || isNaN(proposed.cols) || isNaN(proposed.rows)) return;
    const cols = proposed.cols;
    const rows = proposed.rows;
    if (entry.term.cols !== cols || entry.term.rows !== rows) {
      const buffer = entry.term.buffer.active;
      const atBottom = buffer.viewportY === buffer.baseY;
      entry.term.resize(cols, rows);
      if (atBottom) entry.term.scrollToBottom();
    }
    resetHorizontalScroll(entry.slot);
    // Avoid `entry.term.refresh()` / `_renderService.clear()` on reflow: ConPTY + Ink
    // already repaints on resize, and only send resize when dimensions actually changed.
    if (
      entry.ws &&
      entry.ws.readyState === WebSocket.OPEN &&
      (entry.lastSentCols !== cols || entry.lastSentRows !== rows)
    ) {
      entry.lastSentCols = cols;
      entry.lastSentRows = rows;
      entry.ws.send(JSON.stringify({ type: "resize", cols, rows }));
    }
  } catch {}
}

export function disposeTerminal(sessionId) {
  const entry = state.termPool[sessionId];
  if (!entry) return;
  entry.disposed = true;
  if (entry.clearTimers) entry.clearTimers();
  try {
    if (entry.ws) entry.ws.close();
  } catch {}
  try {
    entry.term.dispose();
  } catch {}
  if (entry.slot && entry.slot.parentElement) {
    entry.slot.parentElement.removeChild(entry.slot);
  }
  delete state.termPool[sessionId];
  if (state.activeSessionId === sessionId) {
    state.activeSessionId = null;
  }
}

export function detachTerminal() {
  for (const entry of Object.values(state.termPool)) {
    entry.slot.classList.remove("slot-active");
  }
  state.activeSessionId = null;
}

export function attachTerminal(sessionId) {
  let entry = state.termPool[sessionId];
  if (!entry) {
    entry = createTerminalEntry(sessionId);
  } else if (!entry.exited && entry.ensureConnected) {
    entry.ensureConnected();
  }

  for (const [sid, item] of Object.entries(state.termPool)) {
    item.slot.classList.toggle("slot-active", sid === sessionId);
  }
  state.activeSessionId = sessionId;
  updateLocateButton();
  const focused = document.activeElement;
  requestAnimationFrame(() => {
    if (state.activeSessionId !== sessionId) return;
    fitTerminal();
    try {
      entry.term.refresh(0, Math.max(0, entry.term.rows - 1));
      if ((focused === document.activeElement || document.activeElement === document.body)
          && !document.querySelector(".modal:not(.hidden)")) entry.term.focus();
    } catch {}
  });
}

export async function closeTerminalSockets() {
  const closures = [];
  for (const entry of Object.values(state.termPool)) {
    entry.clearTimers();
    const ws = entry.ws;
    if (!ws || ws.readyState === WebSocket.CLOSED) continue;
    entry.ws = null;
    closures.push(new Promise(resolve => ws.addEventListener("close", resolve, {once:true})));
    ws.close();
  }
  await Promise.race([Promise.all(closures), new Promise(resolve => setTimeout(resolve, 1500))]);
}

export function reconnectActiveTerminals() {
  for (const entry of Object.values(state.termPool)) {
    if (!entry.disposed && !entry.exited && entry.ensureConnected) {
      entry.ensureConnected();
    }
  }
}

export function disposeTerminals() {
  state.termResizeObserver?.disconnect();
  clearTimeout(fitTimer);
  Object.keys(state.termPool).forEach(disposeTerminal);
}
