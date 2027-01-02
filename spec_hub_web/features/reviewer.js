import { state, listen } from "../core/state.js?v=72";
import { escapeHtml, showBanner } from "../core/ui.js?v=72";
import { api, readLatest, restoreOnce } from "../core/http.js?v=72";
import { estimateTerminalDims, detachTerminal, attachTerminal } from "./terminal.js?v=72";
import { applyPaneVisibility } from "./workspace.js?v=72";
import { renderSpecGroups } from "./specs.js?v=72";
import { renderMarkdown } from "./document.js?v=72";
import { formatSessionHint, renderSessionProfile } from "./tabs.js?v=72";

import { openDecisions } from "./suggestions.js?v=72";

export const reviewerProfile = {
  repoRoot: "",
  assets: [],
  selectedAssetId: null,
  session: null,
};

function renderReviewerAssetSelect() {
  const select = document.getElementById("reviewer-asset-select");
  if (!select) return;
  const assets = reviewerProfile.assets || [];
  select.innerHTML = "";
  const groups = new Map();
  for (const item of assets) {
    const key = item.group || "other";
    let groupEl = groups.get(key);
    if (!groupEl) {
      groupEl = document.createElement("optgroup");
      groupEl.label = item.group_label || key;
      groups.set(key, groupEl);
      select.appendChild(groupEl);
    }
    const opt = document.createElement("option");
    opt.value = item.id;
    opt.textContent = item.title || item.id;
    groupEl.appendChild(opt);
  }
  if (reviewerProfile.selectedAssetId) {
    select.value = reviewerProfile.selectedAssetId;
  }
}

function renderReviewerDoc({ preserveScroll = false } = {}) {
  const assets = reviewerProfile.assets || [];
  const current = assets.find((a) => a.id === reviewerProfile.selectedAssetId) || assets[0] || null;
  if (current) {
    reviewerProfile.selectedAssetId = current.id;
  }
  renderReviewerAssetSelect();
  renderMarkdown(current ? current.content : "（未找到偏好或 Prompt 文档）", {
    preserveScroll,
    slug: current ? `reviewer:${current.id}` : "reviewer:empty",
    diff: current ? current.diff || "" : "",
  });
}

export function renderReviewerTerminalTabs() {
  const tabsEl = document.getElementById("terminal-tabs");
  const chatBtn = document.getElementById("btn-open-chat");
  const verifyBtn = document.getElementById("btn-open-verify");
  const startBtn = document.getElementById("btn-start-session");
  const freshBtn = document.getElementById("btn-fresh-session");
  freshBtn.classList.add("hidden");
  const stopBtn = document.getElementById("btn-stop-session");
  if (!tabsEl) return;

  tabsEl.innerHTML = "";
  if (chatBtn) chatBtn.classList.add("hidden");
  if (verifyBtn) verifyBtn.classList.add("hidden");

  const sess = reviewerProfile.session;
  renderSessionProfile(sess);
  const alive = !!(sess && sess.status !== "exited");
  const dotStatus = alive ? sess.status : "none";
  const hint = formatSessionHint(sess, "in_progress");

  const tab = document.createElement("button");
  tab.type = "button";
  tab.role = "tab";
  tab.className = "term-tab active";
  tab.dataset.tabId = "reviewer";
  tab.dataset.tabKind = "reviewer";
  tab.setAttribute("aria-selected", "true");
  tab.title = alive
    ? `Reviewer 人设迭代会话 (${hint}) · ${sess.cwd || ""}`
    : "Reviewer 人设迭代会话（未启动）";
  tab.innerHTML = `
    <span class="status-dot dot-${dotStatus}"></span>
    <span class="term-tab-label">Reviewer 人设</span>
    <span class="term-tab-meta">${escapeHtml(hint)}</span>
  `;
  tabsEl.appendChild(tab);

  freshBtn.classList.toggle("hidden", alive);
  startBtn.classList.toggle("hidden", alive);
  stopBtn.classList.toggle("hidden", !alive);
}

export async function refreshReviewerProfile({ preserveScroll = true } = {}) {
  const selection = state.selection;
  const data = await readLatest("/api/reviewer/profile");
  if (selection !== state.selection) return;
  reviewerProfile.repoRoot = data.repo_root || "";
  reviewerProfile.assets = Array.isArray(data.assets) ? data.assets : [];
  if (data.session) {
    reviewerProfile.session = data.session;
  } else if (reviewerProfile.session && reviewerProfile.session.status !== "exited") {
    reviewerProfile.session = null;
  }
  if (state.workspaceMode === "reviewer") {
    const count = data.suggestions.pending;
    const button = document.getElementById("review-decisions");
    button.classList.remove("hidden");
    button.textContent = "偏好建议 · " + count;
    renderReviewerDoc({ preserveScroll });
    renderReviewerTerminalTabs();
  }
}

export async function ensureReviewerSession({ resume = true } = {}) {
  const selection = state.selection;
  const dims = estimateTerminalDims();
  const res = await restoreOnce("/api/reviewer/session", { reuse_existing: true, resume, ...dims });
  if (selection !== state.selection) return;
  if (res && res.session) {
    reviewerProfile.session = res.session;
    if (state.workspaceMode === "reviewer") {
      renderReviewerTerminalTabs();
      applyPaneVisibility({ showAgent: true, showDoc: true });
      attachTerminal(res.session.session_id);
    }
  }
}

async function openReviewerWorkspace() {
  const selection = ++state.selection;
  detachTerminal();
  state.workspaceMode = "reviewer";
  state.selectedSlug = null;
  state.selectedSpec = null;
  document.getElementById("feedback-banner").classList.add("hidden");
  for (const id of ["ws-project", "ws-title"]) {
    document.getElementById(id).textContent = "";
    document.getElementById(id).title = "";
  }

  renderSpecGroups();
  const reviewerBtn = document.getElementById("btn-reviewer-profile");
  if (reviewerBtn) reviewerBtn.classList.add("active");

  document.getElementById("empty-state").classList.add("hidden");
  document.getElementById("spec-workspace").classList.remove("hidden");

  document.getElementById("ws-code").textContent = "Reviewer 人设";
  document.getElementById("ws-ext-links").innerHTML = "";
  document.getElementById("btn-stage-action").classList.add("hidden");
  document.getElementById("btn-quick-archive").classList.add("hidden");
  document.getElementById("phases-bar").classList.add("hidden");
  const agentToggleBtn = document.getElementById("btn-toggle-agent");
  if (agentToggleBtn) agentToggleBtn.classList.remove("hidden");
  const assetSelect = document.getElementById("reviewer-asset-select");
  if (assetSelect) assetSelect.classList.remove("hidden");

  try {
    await refreshReviewerProfile({ preserveScroll: false });
    if (selection !== state.selection) return;
    document.getElementById("btn-open-dir").title = `Spec Hub 仓库：${reviewerProfile.repoRoot}`;
    applyPaneVisibility({ showAgent: true, showDoc: true });
    const sess = reviewerProfile.session;
    if (sess && sess.status !== "exited") {
      renderReviewerTerminalTabs();
      attachTerminal(sess.session_id);
    } else {
      await ensureReviewerSession();
    }
  } catch (err) {
    showBanner(`打开 Reviewer 人设工作区失败: ${err.message}`, "error");
  }
}

export function wireReviewer() {
  listen(document.getElementById("review-decisions"), "click", () => openDecisions());
  listen(document.getElementById("btn-reviewer-profile"), "click", openReviewerWorkspace);
  listen(document.getElementById("reviewer-asset-select"), "change", (e) => {
    reviewerProfile.selectedAssetId = e.target.value;
    renderReviewerDoc({ preserveScroll: false });
  });
}
