import { openGateModal, updateLocateButton } from "./workflow.js?v=76";
import {
  state,
  getSpecMainSession,
  getSpecSideSessions,
  upsertSpecSession,
  getActiveTabForSpec,
  listen,
} from "../core/state.js?v=76";
import { escapeHtml, showBanner } from "../core/ui.js?v=76";
import { api } from "../core/http.js?v=76";
import { estimateTerminalDims, disposeTerminal, detachTerminal, attachTerminal } from "./terminal.js?v=76";
import { applyPaneVisibility } from "./workspace.js?v=76";
import { loadSpecs } from "./specs.js?v=76";
import { reviewerProfile, renderReviewerTerminalTabs } from "./reviewer.js?v=76";

export function formatSessionHint(session, specStatus) {
  if (!session || session.status === "exited") return "未启动";
  if (session.status === "waiting") {
    return session.active_tool ? `等待确认 (${session.active_tool})` : "等待确认";
  }
  if (session.status === "idle") return "待命";
  if (session.active_tool) return session.active_tool;
  if (session.mode === "verify") return "验证中";
  if (session.mode === "chat") return "对话中";
  return specStatus === "draft" ? "起草中" : session.resumed ? "已恢复" : "运行中";
}

export function renderSessionProfile(session) {
  const label = document.getElementById("session-profile");
  label.textContent = session && session.status !== "exited"
    ? [session.agent, session.model, session.effort].filter(Boolean).join(" · ") : "";
  label.title = label.textContent;
}

export function renderTerminalTabs() {
  updateLocateButton();
  const tabsEl = document.getElementById("terminal-tabs");
  const chatBtn = document.getElementById("btn-open-chat");
  const verifyBtn = document.getElementById("btn-open-verify");
  const startBtn = document.getElementById("btn-start-session");
  const freshBtn = document.getElementById("btn-fresh-session");
  freshBtn.classList.add("hidden");
  const stopBtn = document.getElementById("btn-stop-session");
  if (!tabsEl) return;

  const focusedTab = document.activeElement?.closest("#terminal-tabs [data-tab-id]");
  const closing = document.activeElement?.classList.contains("term-tab-close");
  tabsEl.innerHTML = "";
  const sp = state.selectedSpec;
  const specStatus = sp ? sp.status : "";
  const isArchived = specStatus === "archived" || specStatus === "done";

  if (!sp || (isArchived && !sp.archive_job)) {
    renderSessionProfile(null);
    const mainTab = document.createElement("button");
    mainTab.type = "button";
    mainTab.className = "term-tab active";
    mainTab.dataset.tabId = "main";
    mainTab.innerHTML = `<span class="status-dot dot-none"></span><span class="term-tab-label">${isArchived ? "已归档" : "开发"}</span>`;
    tabsEl.appendChild(mainTab);
    if (chatBtn) chatBtn.classList.add("hidden");
    verifyBtn.classList.add("hidden");
    startBtn.classList.add("hidden");
    stopBtn.classList.add("hidden");
    return;
  }

  if (chatBtn) chatBtn.classList.toggle("hidden", isArchived);
  verifyBtn.classList.toggle("hidden", isArchived);

  const activeTab = getActiveTabForSpec(sp);
  state.activeTabBySpec[sp.slug] = activeTab;
  const mainSess = getSpecMainSession(sp);
  renderSessionProfile(activeTab === "main" ? mainSess : getSpecSideSessions(sp).find(s => s.session_id === activeTab));
  const mainAlive = !!(mainSess && mainSess.status !== "exited");
  const mainDotStatus = mainAlive ? mainSess.status : "none";
  const mainHint = formatSessionHint(mainSess, specStatus);

  // Fixed Main Tab ("开发") — never closable via ×
  const mainTab = document.createElement("button");
  mainTab.type = "button";
  mainTab.role = "tab";
  mainTab.className = "term-tab" + (activeTab === "main" ? " active" : "");
  mainTab.dataset.tabId = "main";
  mainTab.dataset.tabKind = "main";
  mainTab.setAttribute("aria-selected", String(activeTab === "main"));
  mainTab.title = mainAlive
    ? `${[mainSess.agent, mainSess.model, mainSess.effort].filter(Boolean).join(" · ")} (${mainHint})${mainSess.cwd ? " · " + mainSess.cwd : ""}`
    : "主开发会话（未启动）";
  mainTab.innerHTML = `
    <span class="status-dot dot-${mainDotStatus}"></span>
    <span class="term-tab-label">主会话</span>
    <span class="term-tab-meta">${escapeHtml(mainHint)}</span>
  `;
  mainTab.addEventListener("click", () => switchTerminalTab("main"));
  tabsEl.appendChild(mainTab);

  // Dynamic Side Tabs (Verify: "验证: <label>", Chat: "<label>") — each with Hook dot + × close button
  const sideSessions = getSpecSideSessions(sp);
  for (const vs of sideSessions) {
    const isActive = activeTab === vs.session_id;
    const isChat = vs.mode === "chat";
    const vTitle = vs.label || vs.project || (isChat ? "会话" : "Verify");
    const tabLabel = vs.draft_history ? "草稿记录" : isChat ? vTitle : `验证: ${vTitle}`;
    const vHint = formatSessionHint(vs, specStatus);
    const tab = document.createElement("div");
    tab.role = "tab";
    tab.tabIndex = 0;
    tab.className = "term-tab" + (isActive ? " active" : "");
    tab.dataset.tabId = vs.session_id;
    tab.dataset.tabKind = vs.draft_history ? "draft" : isChat ? "chat" : "verify";
    tab.dataset.sessionId = vs.session_id;
    tab.setAttribute("aria-selected", String(isActive));
    tab.title = `${tabLabel} (${vHint})${vs.cwd ? "\n目录: " + vs.cwd : ""}${vs.report_path ? "\n报告: " + vs.report_path : ""}`;
    tab.innerHTML = `
      <span class="status-dot dot-${escapeHtml(vs.status || "none")}"></span>
      <span class="term-tab-label">${escapeHtml(tabLabel)}</span>
    `;
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "term-tab-close";
    const active = vs.status !== "exited" && !state.termPool[vs.session_id]?.exited;
    closeBtn.title = active ? `结束会话并关闭「${tabLabel}」` : `关闭「${tabLabel}」页签`;
    closeBtn.setAttribute("aria-label", closeBtn.title);
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (!active) return closeSideTab(vs.session_id);
      confirmEndSession(tabLabel, () => {
        if (getSpecSideSessions(state.selectedSpec).some(item => item.session_id === vs.session_id))
          return closeSideTab(vs.session_id);
      });
    });
    tab.appendChild(closeBtn);
    tab.addEventListener("click", () => switchTerminalTab(vs.session_id));
    tab.addEventListener("keydown", (e) => {
      if (e.target !== tab) return;
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        switchTerminalTab(vs.session_id);
      }
    });
    tabsEl.appendChild(tab);
  }

  if (focusedTab) {
    const tab = tabsEl.querySelector(`[data-tab-id="${CSS.escape(focusedTab.dataset.tabId)}"]`);
    (closing ? tab?.querySelector(".term-tab-close") : tab)?.focus({ preventScroll: true });
  }

  // Main-session lifecycle actions
  const canResume = !!(sp.codex_thread_id || sp.claude_session_id);
  freshBtn.classList.toggle("hidden", mainAlive || !canResume || activeTab !== "main");
  startBtn.textContent = canResume ? "恢复会话" : "启动会话";
  if (activeTab === "main") {
    if (mainAlive) {
      startBtn.classList.add("hidden");
      stopBtn.classList.remove("hidden");
    } else {
      startBtn.classList.remove("hidden");
      stopBtn.classList.add("hidden");
    }
  } else {
    startBtn.classList.add("hidden");
    stopBtn.classList.add("hidden");
  }
}

export function switchTerminalTab(tabId) {
  const sp = state.selectedSpec;
  if (!sp) return;
  state.activeTabBySpec[sp.slug] = tabId;
  renderTerminalTabs();

  if (tabId === "main") {
    const mainSess = getSpecMainSession(sp);
    if (mainSess && mainSess.status !== "exited") {
      attachTerminal(mainSess.session_id);
    } else {
      detachTerminal();
    }
    return;
  }

  const target = getSpecSideSessions(sp).find((v) => v.session_id === tabId);
  if (target) {
    attachTerminal(target.session_id);
  } else {
    state.activeTabBySpec[sp.slug] = "main";
    renderTerminalTabs();
  }
}

async function closeSideTab(sessionId) {
  const selection = state.selection;
  try {
    await api(`/api/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
  } catch (err) {
    if (err.status !== 404) {
      showBanner(`关闭会话失败: ${err.message}`, "error");
      return;
    }
  }
  disposeTerminal(sessionId);
  const sp = state.selectedSpec;
  if (sp && selection === state.selection) {
    if (Array.isArray(sp.sessions)) {
      sp.sessions = sp.sessions.filter((s) => s.session_id !== sessionId);
    }
    if (state.activeTabBySpec[sp.slug] === sessionId) {
      state.activeTabBySpec[sp.slug] = "main";
    }
    renderTerminalTabs();
    const activeTab = getActiveTabForSpec(sp);
    if (activeTab === "main") {
      const mainSess = getSpecMainSession(sp);
      if (mainSess && mainSess.status !== "exited") {
        attachTerminal(mainSess.session_id);
      } else {
        detachTerminal();
      }
    }
  }
  await loadSpecs({ syncSelected: true });
}

async function launchChatSession() {
  const selection = state.selection;
  const sp = state.selectedSpec;
  if (!sp || sp.kind === "lesson" || sp.status === "archived" || sp.status === "done") return;
  const btn = document.getElementById("btn-open-chat");
  if (btn) btn.disabled = true;
  try {
    const dims = estimateTerminalDims();
    const res = await api(
      `/api/specs/${encodeURIComponent(sp.slug)}/chat-sessions`,
      {
        method: "POST",
        body: JSON.stringify({ ...dims }),
      }
    );
    const sess = res && res.session;
    if (state.selection !== selection) return loadSpecs({ syncSelected: true });
    if (sess) {
      upsertSpecSession(state.selectedSpec, sess);
      applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
      switchTerminalTab(sess.session_id);
      showBanner(`已新开独立会话「${sess.label || "会话"}」`, "info");
    }
    await loadSpecs();
  } catch (err) {
    showBanner(`新开会话失败: ${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function confirmEndSession(label, end) {
  const selection = state.selection;
  openGateModal({
    title: `结束「${label}」？`,
    subtitle: "将停止此会话中的任务，未发送的输入会丢失。",
    forceLabel: "确认结束",
    onForce: () => {
      if (selection === state.selection) return end();
    },
  });
}

export function wireTabs() {
  listen(document.getElementById("btn-open-chat"), "click", launchChatSession);
  listen(document.getElementById("btn-stop-session"), "click", () => {
    const reviewer = state.workspaceMode === "reviewer";
    const current = () => reviewer ? reviewerProfile.session : getSpecMainSession(state.selectedSpec);
    const session = current();
    if (!session) return;
    const sid = session.session_id;
    const selection = state.selection;
    confirmEndSession(reviewer ? "Reviewer 人设" : "主会话", async () => {
      if (current()?.session_id !== sid) return;
      try {
        await api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" });
        disposeTerminal(sid);
        if (selection !== state.selection || current()?.session_id !== sid) return;
        if (reviewer) {
          reviewerProfile.session = null;
          renderReviewerTerminalTabs();
          applyPaneVisibility({ showAgent: true, showDoc: true });
          return;
        }
        const sp = state.selectedSpec;
        if (session.thread_id) sp.codex_thread_id = session.thread_id;
        sp.session = null;
        sp.sessions = (sp.sessions || []).filter(s => s.session_id !== sid);
        renderTerminalTabs();
        const remaining = getSpecSideSessions(sp).find(s => s.status !== "exited");
        if (remaining) switchTerminalTab(remaining.session_id);
        else applyPaneVisibility({ showAgent: true, showDoc: true });
        await loadSpecs();
      } catch (err) {
        showBanner(err.message, "error");
      }
    });
  });
}
