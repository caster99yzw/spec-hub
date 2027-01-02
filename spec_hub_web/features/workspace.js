import { updateLocateButton } from "./workflow.js?v=76";
import {
  state,
  getSpecSessions,
  getSpecMainSession,
  getSpecSideSessions,
  upsertSpecSession,
  getActiveTabForSpec,
  listen,
} from "../core/state.js?v=76";
import { showBanner } from "../core/ui.js?v=76";
import { api, readLatest, restoreOnce } from "../core/http.js?v=76";
import {
  estimateTerminalDims,
  scheduleFitTerminal,
  fitTerminal,
  detachTerminal,
  attachTerminal,
} from "./terminal.js?v=76";
import { loadSpecs, renderSpecGroups } from "./specs.js?v=76";
import { renderWorkspaceMetadataAndDoc } from "./document.js?v=76";
import { renderTerminalTabs } from "./tabs.js?v=76";
import { closeVerifyModal, restoreVerifySessionsForSpec } from "./verify.js?v=76";
import { reviewerProfile, renderReviewerTerminalTabs, ensureReviewerSession } from "./reviewer.js?v=76";

export function applyPaneVisibility({ showAgent, showDoc }) {
  // Always keep at least one pane visible
  if (!showAgent && !showDoc) {
    showDoc = true;
  }
  state.showAgent = !!showAgent;
  updateLocateButton();
  state.showDoc = !!showDoc;

  const mode =
    state.showAgent && state.showDoc
      ? "split"
      : state.showAgent
        ? "terminal"
        : "doc";
  document.getElementById("workspace-body").className = `workspace-body view-${mode}`;

  const agentBtn = document.getElementById("btn-toggle-agent");
  const docBtn = document.getElementById("btn-toggle-doc");
  if (agentBtn) {
    agentBtn.classList.toggle("active", state.showAgent);
    agentBtn.setAttribute("aria-pressed", String(state.showAgent));
  }
  if (docBtn) {
    docBtn.classList.toggle("active", state.showDoc);
    docBtn.setAttribute("aria-pressed", String(state.showDoc));
  }
  if (state.showAgent) {
    scheduleFitTerminal();
  }
}

export function isAgentDisabledForSpec(sp) {
  if (!sp) return true;
  if (sp.status === "archived" || sp.status === "done") return !sp.archive_job;
  if (sp.kind === "lesson" && sp.status !== "draft" && sp.status !== "in_progress") return true;
  return false;
}

async function toggleAgentPane() {
  if (state.workspaceMode === "reviewer") {
    if (state.showAgent) {
      applyPaneVisibility({ showAgent: false, showDoc: true });
      return;
    }
    applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
    const sess = reviewerProfile.session;
    if (sess && sess.status !== "exited") {
      renderReviewerTerminalTabs();
      attachTerminal(sess.session_id);
    } else {
      await ensureReviewerSession();
    }
    return;
  }
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  if (isAgentDisabledForSpec(sp)) return;

  if (state.showAgent) {
    // Closing Agent falls back to Doc-only
    applyPaneVisibility({ showAgent: false, showDoc: true });
    return;
  }

  // Opening Agent: keep current Doc visibility (split if Doc is open, terminal-only otherwise)
  applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
  const activeTab = getActiveTabForSpec(sp);
  if (activeTab !== "main") {
    renderTerminalTabs();
    attachTerminal(activeTab);
    return;
  }
  const mainSess = getSpecMainSession(sp);
  const hasLiveMain = !!(mainSess && mainSess.status !== "exited");
  if (!hasLiveMain) {
    await startAgentSession({ preserveLayout: true });
  } else {
    renderTerminalTabs();
    attachTerminal(mainSess.session_id);
  }
}

function toggleDocPane() {
  if (state.workspaceMode === "reviewer") {
    if (state.showDoc) {
      if (!state.showAgent) return;
      applyPaneVisibility({ showAgent: true, showDoc: false });
    } else {
      applyPaneVisibility({ showAgent: state.showAgent, showDoc: true });
    }
    return;
  }
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  const isReadOnly = sp.status === "archived" || sp.status === "done";
  if (isReadOnly) return;

  if (state.showDoc) {
    // Closing Doc requires Agent to stay visible
    if (!state.showAgent) return;
    applyPaneVisibility({ showAgent: true, showDoc: false });
  } else {
    applyPaneVisibility({ showAgent: state.showAgent, showDoc: true });
  }
}

export async function selectSpec(slug, createdSession = null) {
  // The command palette can switch workspaces over an open Verify dialog.
  closeVerifyModal();
  const selection = ++state.selection;
  const current = () => selection === state.selection && slug === state.selectedSlug;
  detachTerminal();
  state.selectedSpec = null;
  document.getElementById("feedback-banner").classList.add("hidden");
  renderWorkspace();
  state.workspaceMode = "spec";
  const reviewerBtn = document.getElementById("btn-reviewer-profile");
  if (reviewerBtn) reviewerBtn.classList.remove("active");
  const assetSelect = document.getElementById("reviewer-asset-select");
  if (assetSelect) assetSelect.classList.add("hidden");
  document.getElementById("review-decisions").classList.add("hidden");

  state.selectedSlug = slug;
  let sp;
  try {
    sp = await readLatest(`/api/specs/${encodeURIComponent(slug)}`);
  } catch (error) {
    if (current()) showBanner(error.message, "error");
    return;
  }
  if (!current()) return;
  if (createdSession) {
    upsertSpecSession(sp, createdSession);
    state.activeTabBySpec[slug] = "main";
  }
  state.selectedSpec = sp;
  renderSpecGroups();
  renderWorkspace();
  if (!createdSession) await restoreSessions(sp, current);
}

async function restoreSessions(sp, current) {
  const hasLiveSession = !!(sp.session && sp.session.status !== "exited");
  let restoredMain = false;

  if (!hasLiveSession && !sp.archive_job) {
    const isLesson = sp.kind === "lesson";
    const isDraft = !isLesson && sp.status === "draft";
    const shouldResumeMain =
      (isLesson && (sp.status === "draft" || sp.status === "in_progress")) ||
      isDraft ||
      (sp.status === "in_progress" && !!(sp.codex_thread_id || sp.claude_session_id));
    if (shouldResumeMain) {
      try {
        const dims = estimateTerminalDims();
        const sess = await restoreOnce(`/api/specs/${encodeURIComponent(sp.slug)}/session`, { resume: true, ...dims });
        if (current()) {
          upsertSpecSession(state.selectedSpec, sess);
          state.activeTabBySpec[sp.slug] = "main";
          renderTerminalTabs();
          applyPaneVisibility({ showAgent: true, showDoc: isDraft || isLesson });
          attachTerminal(sess.session_id);
          restoredMain = !!sess.resumed;
          if (!restoredMain && sp.status === "in_progress") {
            showBanner("原会话未恢复，已保留文档与阶段进度。请核对新终端后再执行。", "warn");
          }
        }
      } catch (err) {
        if (!current()) return;
        showBanner(
          isDraft
            ? `启动草稿会话失败: ${err.message}`
            : isLesson
              ? `启动 Lesson 会话失败: ${err.message}`
              : `自动恢复会话失败: ${err.message}`,
          "warn"
        );
      }
    }
  }

  if (!current()) return;
  // Restore any unclosed Verify tabs that were running before workbench shutdown
  const restoredVerifyCount = sp.archive_job ? 0 : await restoreVerifySessionsForSpec(sp, {
    current,
    showAgentIfRestored: !hasLiveSession && !restoredMain,
  });

  if (current()) {
    if (restoredMain && restoredVerifyCount > 0) {
      showBanner(
        `已自动恢复 ${sp.code} 的主会话与 ${restoredVerifyCount} 个验证会话`,
        "info"
      );
    } else if (restoredMain) {
      showBanner(
        sp.session?.mode === "create"
          ? `已自动恢复 ${sp.code} 的草稿会话`
          : `已自动恢复 ${sp.code} 的 Agent 会话`,
        "info"
      );
    } else if (restoredVerifyCount > 0) {
      showBanner(
        `已自动恢复 ${sp.code} 的 ${restoredVerifyCount} 个验证会话`,
        "info"
      );
    }
    if (restoredMain || restoredVerifyCount > 0 || (!hasLiveSession && sp.status === "draft")) {
      await loadSpecs();
    }
  }
}

export function renderWorkspace() {
  const emptyEl = document.getElementById("empty-state");
  const wsEl = document.getElementById("spec-workspace");

  if (!state.selectedSpec) {
    emptyEl.classList.remove("hidden");
    wsEl.classList.add("hidden");
    return;
  }

  emptyEl.classList.add("hidden");
  wsEl.classList.remove("hidden");

  const sp = state.selectedSpec;
  renderWorkspaceMetadataAndDoc(sp, { preserveScroll: false });

  if (isAgentDisabledForSpec(sp)) {
    detachTerminal();
    applyPaneVisibility({ showAgent: false, showDoc: true });
    return;
  }

  const activeTab = getActiveTabForSpec(sp);
  state.activeTabBySpec[sp.slug] = activeTab;
  const mainSess = getSpecMainSession(sp);
  const activeSide =
    activeTab !== "main"
      ? getSpecSideSessions(sp).find((v) => v.session_id === activeTab) || null
      : null;
  const hasAnyLive = getSpecSessions(sp).some((s) => s.status !== "exited");

  renderTerminalTabs();
  if (activeSide) {
    applyPaneVisibility({ showAgent: true, showDoc: sp.status !== "in_progress" });
    attachTerminal(activeSide.session_id);
  } else if (mainSess && mainSess.status !== "exited") {
    // in_progress defaults to Agent-only primary viewport; draft/saved with live discussion show split
    applyPaneVisibility({ showAgent: true, showDoc: sp.status !== "in_progress" });
    attachTerminal(mainSess.session_id);
  } else if (hasAnyLive) {
    const firstSide = getSpecSideSessions(sp).find((v) => v.status !== "exited");
    if (firstSide) {
      state.activeTabBySpec[sp.slug] = firstSide.session_id;
      renderTerminalTabs();
      applyPaneVisibility({ showAgent: true, showDoc: sp.status !== "in_progress" });
      attachTerminal(firstSide.session_id);
    } else {
      detachTerminal();
      applyPaneVisibility({ showAgent: false, showDoc: true });
    }
  } else {
    detachTerminal();
    applyPaneVisibility({ showAgent: false, showDoc: true });
  }
}

async function startAgentSession({ preserveLayout = false, fresh = false }) {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  const selection = state.selection;
  try {
    const shouldResume = !fresh && sp.status !== "archived" && sp.status !== "done";
    const dims = estimateTerminalDims();
    const path = `/api/specs/${encodeURIComponent(sp.slug)}/session`;
    const sess = shouldResume
      ? await restoreOnce(path, { resume: true, ...dims })
      : await api(path, { method: "POST", body: JSON.stringify({ resume: false, ...dims }) });
    if (selection !== state.selection || state.selectedSlug !== sp.slug) return loadSpecs();
    upsertSpecSession(state.selectedSpec, sess);
    state.activeTabBySpec[sp.slug] = "main";
    if (sess.claude_session_id) state.selectedSpec.claude_session_id = sess.claude_session_id;
    if (sess.thread_id) state.selectedSpec.codex_thread_id = sess.thread_id;
    if (preserveLayout) {
      renderTerminalTabs();
      applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
      attachTerminal(sess.session_id);
    } else {
      renderWorkspace();
    }
    if (sess.resumed) {
      showBanner(`已恢复 ${sp.code} 上次的 Agent 会话`, "info");
    }
    await loadSpecs();
  } catch (err) {
    showBanner(err.message, "error");
  }
}

async function openCurrentProjectDir() {
  if (!state.selectedSpec) return;
  try {
    await api(`/api/specs/${encodeURIComponent(state.selectedSpec.slug)}/open-dir`, {
      method: "POST",
    });
  } catch (err) {
    showBanner(err.message, "error");
  }
}

function wireSidebarResizer() {
  const resizer = document.getElementById("sidebar-resizer");
  const sidebar = document.getElementById("sidebar");
  let dragging = false;

  listen(resizer, "mousedown", () => {
    dragging = true;
    resizer.classList.add("dragging");
    document.body.style.cursor = "col-resize";
  });

  listen(window, "mousemove", (e) => {
    if (!dragging) return;
    sidebar.style.width = `${Math.max(268, Math.min(520, e.clientX))}px`;
  });

  listen(window, "mouseup", () => {
    if (!dragging) return;
    dragging = false;
    resizer.classList.remove("dragging");
    document.body.style.cursor = "";
    fitTerminal();
  });
}

function wirePaneResizer() {
  const resizer = document.getElementById("pane-resizer");
  const bodyEl = document.getElementById("workspace-body");
  if (!resizer || !bodyEl) return;

  const STORAGE_KEY = "spechub.splitRatio";
  const applyRatio = (pct) => {
    const clamped = Math.max(20, Math.min(80, pct));
    bodyEl.style.setProperty("--split-ratio", `${clamped.toFixed(2)}%`);
    return clamped;
  };

  let lastRatio = 50;
  try {
    const saved = parseFloat(localStorage.getItem(STORAGE_KEY) || "");
    if (Number.isFinite(saved)) lastRatio = applyRatio(saved);
  } catch {}

  let dragging = false;

  listen(resizer, "mousedown", (e) => {
    e.preventDefault();
    dragging = true;
    resizer.classList.add("dragging");
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
  });

  listen(window, "mousemove", (e) => {
    if (!dragging) return;
    const rect = bodyEl.getBoundingClientRect();
    if (rect.width <= 0) return;
    lastRatio = applyRatio(((e.clientX - rect.left) / rect.width) * 100);
  });

  listen(window, "mouseup", () => {
    if (!dragging) return;
    dragging = false;
    resizer.classList.remove("dragging");
    document.body.style.cursor = "";
    document.body.style.userSelect = "";
    try {
      localStorage.setItem(STORAGE_KEY, String(lastRatio));
    } catch {}
    fitTerminal();
  });

  listen(resizer, "dblclick", () => {
    lastRatio = applyRatio(50);
    try {
      localStorage.setItem(STORAGE_KEY, "50");
    } catch {}
    fitTerminal();
  });
}

export async function loadAppMeta() {
  try {
    const health = await api("/api/health");
    if (health) {
      if (health.platform) state.hostPlatform = health.platform;
      if (typeof health.windows_build === "number") state.windowsBuild = health.windows_build;
    }
    const versionDisplay = health && health.version_display;
    if (!versionDisplay) return;
    const versionEl = document.getElementById("app-version");
    if (versionEl) {
      versionEl.textContent = versionDisplay;
      versionEl.title = `Spec Hub ${versionDisplay}`;
    }
    document.title = `Spec Hub ${versionDisplay}`;
  } catch (_) {
    // Non-fatal: version badge stays blank if health probe fails
  }
}

export function wireWorkspace() {
  wireSidebarResizer();
  wirePaneResizer();
  listen(document.getElementById("btn-open-dir"), "click", openCurrentProjectDir);
  listen(document.getElementById("btn-toggle-agent"), "click", toggleAgentPane);
  listen(document.getElementById("btn-toggle-doc"), "click", toggleDocPane);

  listen(document.getElementById("btn-fresh-session"), "click", () => {
    if (state.workspaceMode === "reviewer") {
      ensureReviewerSession({resume:false}).catch(err => showBanner(err.message, "error"));
    } else {
      startAgentSession({preserveLayout:true, fresh:true});
    }
  });

  listen(document.getElementById("btn-start-session"), "click", () => {
    if (state.workspaceMode === "reviewer") {
      ensureReviewerSession().catch((err) => showBanner(err.message, "error"));
      return;
    }
    startAgentSession({ preserveLayout: true });
  });
}
