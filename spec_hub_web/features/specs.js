import { state, getSpecSessions, getSpecSideSessions, aggregateSpecStatus, lifetime, listen } from "../core/state.js?v=76";
import { escapeHtml, showBanner } from "../core/ui.js?v=76";
import { api, readLatest } from "../core/http.js?v=76";
import { selectSpec, renderWorkspace } from "./workspace.js?v=76";
import { loadProjects } from "./projects.js?v=76";
import { renderWorkspaceMetadataAndDoc } from "./document.js?v=76";
import { archiveLabel } from "./archive.js?v=76";
import { renderPhasesBar } from "./workflow.js?v=76";
import { renderTerminalTabs } from "./tabs.js?v=76";
import { agentUI } from "./agents.js?v=76";

const STATUS_GROUPS = [
  { key: "draft", label: "草稿" },
  { key: "in_progress", label: "开发中" },
  { key: "archiving", label: "归档中" },
  { key: "archived", label: "归档" },
  { key: "lesson_distilling", label: "提炼中" },
  { key: "lesson", label: "教训" },
];

let listRequest = 0;
let detailRequest = 0;
function listPath() {
  const q = document.getElementById("search-input").value.trim();
  const params = new URLSearchParams();
  params.set("kind", "all");
  if (state.selectedProject) params.set("project", state.selectedProject);
  if (q) params.set("q", q);
  return `/api/specs?${params}`;
}

export async function loadSpecs({ syncSelected = false } = {}) {
  const request = ++listRequest;
  const selection = state.selection;
  const path = listPath();
  const specsRes = await readLatest(path);
  if (path !== listPath() || request !== listRequest) return;
  updateList(specsRes);
  if (selection === state.selection && syncSelected) await refreshSelectedSpec();
}

// Status responses include session metadata, but the Markdown with updated
// front matter is only available from the detail endpoint.
export async function refreshAfterWrite(slug, summary = null) {
  const index = state.specs.findIndex(item => item.slug === slug);
  if (summary?.slug === slug && index >= 0 && !document.getElementById("search-input").value.trim()) {
    updateList(state.specs.map((item, i) => i === index ? summary : item));
  } else {
    await loadSpecs();
  }
  if (state.selectedSlug === slug) await refreshSelectedSpec(true);
}

function updateList(items) {
  state.specs = items;

  const activeCount = state.specs.reduce(
    (sum, s) => sum + getSpecSessions(s).filter((sess) => sess.status !== "exited").length,
    0
  );
  const dot = document.getElementById("active-sessions-dot");
  dot.className = "status-dot " + (activeCount > 0 ? "dot-running" : "dot-none");
  document.getElementById("active-sessions-text").textContent = `${activeCount} 个活跃会话`;

  renderSpecGroups();
}

export function renderSpecGroups() {
  const container = document.getElementById("spec-groups");
  const focused = container.contains(document.activeElement) ? document.activeElement.dataset : null;
  container.innerHTML = "";
  const isSearching = document.getElementById("search-input").value.trim().length > 0;
  if (isSearching && !state.specs.length) {
    container.textContent = "未找到匹配的 Spec";
    return;
  }

  for (const grp of STATUS_GROUPS) {
    // Separate LESSON items into "提炼中" (draft/in_progress) and "教训" (saved/done/archived)
    const items = state.specs.filter((s) => {
      if (s.status !== "archived" && s.archive_job && s.archive_job.state !== "done") return grp.key === "archiving";
      if (grp.key === "lesson_distilling") {
        return s.kind === "lesson" && (s.status === "draft" || s.status === "in_progress");
      }
      if (grp.key === "lesson") {
        return s.kind === "lesson" && s.status === "saved";
      }
      if (s.kind === "lesson") {
        return grp.key === "archived" && (s.status === "archived" || s.status === "done");
      }
      if (s.status === "saved") return grp.key === "in_progress";
      return grp.key === "archived"
        ? s.status === "archived" || s.status === "done"
        : s.status === grp.key;
    });
    const block = document.createElement("div");
    block.className = "group-block";

    const collapsed = isSearching ? false : !!state.collapsedGroups[grp.key];
    const header = document.createElement(isSearching ? "div" : "button");
    header.dataset.group = grp.key;
    if (!isSearching) header.setAttribute("aria-expanded", String(!collapsed));
    header.className = `group-header group-${grp.key}`;
    header.innerHTML = `
      <span class="group-title-left"><span>${collapsed ? "▸" : "▾"}</span><span>${grp.label}</span></span>
      <span class="group-count">${items.length}</span>
    `;
    if (!isSearching) header.addEventListener("click", () => {
      state.collapsedGroups[grp.key] = !state.collapsedGroups[grp.key];
      renderSpecGroups();
    });
    block.appendChild(header);

    if (!collapsed && items.length > 0) {
      const list = document.createElement("div");
      list.className = "group-list";

      for (const sp of items) {
        const card = document.createElement("button");
        card.className = "spec-card" + (sp.slug === state.selectedSlug ? " active" : "");
        card.dataset.slug = sp.slug;
        card.title = `${sp.code} ${sp.title}\n${sp.project}`;
        card.addEventListener("click", () => selectSpec(sp.slug));

        const sessStatus = aggregateSpecStatus(sp);
        const liveSideCount = getSpecSideSessions(sp).filter(
          (v) => v.status !== "exited"
        ).length;
        const dotTitle =
          liveSideCount > 0
            ? `会话状态: ${sessStatus}（含 ${liveSideCount} 个扩展页签）`
            : `Agent 会话: ${sessStatus}`;
        const row1 = document.createElement("span");
        row1.className = "spec-card-row1";
        row1.innerHTML = `
          <span class="spec-code">${escapeHtml(sp.code)}</span>
          <span class="spec-card-title">${escapeHtml(sp.title)}</span>
          <span class="status-dot dot-${sessStatus}" title="${escapeHtml(dotTitle)}"></span>
          ${sessStatus === "waiting" ? '<span class="waiting-label">待确认</span>' : ""}
        `;
        card.appendChild(row1);

        const dateText = archiveLabel(sp) || (sp.kind === "spec" && sp.status === "saved" && "待开工") || (sp.doc_date || sp.created_at || "").slice(0, 10);
        const row2 = document.createElement("span");
        row2.className = "spec-card-row2";
        row2.innerHTML = `
          <span class="spec-card-proj">${escapeHtml(sp.project)}</span>
          <span class="spec-card-date">${escapeHtml(dateText)}</span>
        `;
        card.appendChild(row2);

        if (isSearching && sp.snippet) {
          const snip = document.createElement("span");
          snip.className = "spec-snippet";
          snip.textContent = sp.snippet;
          card.appendChild(snip);
        }

        list.appendChild(card);
      }
      block.appendChild(list);
    }

    container.appendChild(block);
  }
  if (focused?.slug) container.querySelector(`[data-slug="${CSS.escape(focused.slug)}"]`)?.focus({preventScroll:true});
  if (focused?.group) container.querySelector(`[data-group="${CSS.escape(focused.group)}"]`)?.focus({preventScroll:true});
}

function specSummaryChanged(cur, summary) {
  if (!cur || !summary) return true;
  if (
    cur.file_mtime_ns !== summary.file_mtime_ns ||
    cur.updated_at !== summary.updated_at ||
    JSON.stringify(cur.preference_version) !== JSON.stringify(summary.preference_version) ||
    cur.status !== summary.status ||
    JSON.stringify(cur.archive_job) !== JSON.stringify(summary.archive_job) ||
    cur.title !== summary.title ||
    cur.codex_thread_id !== summary.codex_thread_id ||
    cur.claude_session_id !== summary.claude_session_id
  ) {
    return true;
  }
  if (JSON.stringify(cur.ext_links || []) !== JSON.stringify(summary.ext_links || [])) {
    return true;
  }
  if (JSON.stringify(cur.phases || []) !== JSON.stringify(summary.phases || [])) {
    return true;
  }
  if (JSON.stringify(cur.ext_data) !== JSON.stringify(summary.ext_data)) return true;
  if (JSON.stringify(cur.workflow || null) !== JSON.stringify(summary.workflow || null)) {
    return true;
  }
  return false;
}

async function refreshSelectedSpec(forceDetail = false) {
  const slug = state.selectedSlug;
  const cur = state.selectedSpec;
  if (!slug || !cur || cur.slug !== slug) return;

  const summary = state.specs.find((s) => s.slug === slug);
  if (!forceDetail && summary && !specSummaryChanged(cur, summary)) {
    // Still keep toolbar/tabs aligned if session metadata drifted
    const prevSess = cur.session || null;
    const nextSess = summary.session || null;
    const prevList = cur.sessions || [];
    const nextList = summary.sessions || (nextSess ? [nextSess] : []);
    if (
      JSON.stringify(prevSess) !== JSON.stringify(nextSess) ||
      JSON.stringify(prevList) !== JSON.stringify(nextList)
    ) {
      cur.session = nextSess;
      cur.sessions = nextList;
      renderPhasesBar(cur);
      renderTerminalTabs();
    }
    return;
  }

  const request = ++detailRequest;
  const fresh = await readLatest(`/api/specs/${encodeURIComponent(slug)}`);
  if (state.selectedSpec !== cur || request !== detailRequest) return;

  state.selectedSpec = fresh;
  if (cur.archive_job && cur.status !== "archived" && fresh.status === "archived") {
    const release = fresh.ext_data?.release;
    const label = release?.tag || release?.commit?.slice(0, 8);
    showBanner(release?.local ? fresh.code + " 已本地提交并归档 · " + label : label ? fresh.code + " 已发布并归档 · " + label : fresh.code + " 已归档");
    delete state.activeTabBySpec[slug];
    renderWorkspace();
    return;
  }
  if (forceDetail) {
    renderWorkspace();
    return;
  }
  renderWorkspaceMetadataAndDoc(fresh, { preserveScroll: true });
  renderTerminalTabs();
}

let paletteItems = [];
let paletteIndex = 0;
let paletteQuery = 0;
export function openCreateModal() {
  agentUI.createOptions();
  document.getElementById("create-modal").classList.remove("hidden");
  document.getElementById("create-idea").focus();
}

export function closeCreateModal() {
  document.getElementById("create-modal").classList.add("hidden");
}

async function launchCreateSession() {
  const selection = state.selection;
  const project = document.getElementById("create-project").value;
  const idea = document.getElementById("create-idea").value.trim();
  if (!project) {
    showBanner("请先选择目标项目", "warn");
    return;
  }
  try {
    const res = await api("/api/sessions/create-spec", {
      method: "POST",
      body: JSON.stringify({ project, idea, profile:agentUI.createProfile() }),
    });
    closeCreateModal();
    document.getElementById("create-idea").value = "";
    if (selection === state.selection) await selectSpec(res.spec.slug, res.session);
    await loadProjects();
    await loadSpecs();
  } catch (err) {
    showBanner(err.message, "error");
  }
}

export function openPalette() {
  const modal = document.getElementById("palette-modal");
  const input = document.getElementById("palette-input");
  modal.classList.remove("hidden");
  input.value = "";
  input.focus();
  queryPalette("");
}

export function closePalette() {
  document.getElementById("palette-modal").classList.add("hidden");
}

async function queryPalette(q) {
  const url = q.trim()
    ? `/api/specs?kind=all&q=${encodeURIComponent(q.trim())}&limit=15`
    : `/api/specs?kind=all&limit=15`;
  const query = ++paletteQuery;
  const items = await readLatest(url);
  if (query !== paletteQuery) return;
  paletteItems = items;
  paletteIndex = 0;
  renderPalette();
}

function renderPalette() {
  const el = document.getElementById("palette-results");
  el.innerHTML = "";
  if (paletteItems.length === 0) {
    el.innerHTML = '<div class="muted" style="padding:14px">未找到匹配的 Spec</div>';
    return;
  }
  paletteItems.forEach((sp, idx) => {
    const row = document.createElement("div");
    row.className = "palette-item" + (idx === paletteIndex ? " selected" : "");
    row.innerHTML = `
      <div class="palette-item-top">
        <span><span class="spec-code">${escapeHtml(sp.code)}</span> ${escapeHtml(sp.title)}</span>
        <span class="muted">${escapeHtml(sp.project)}</span>
      </div>
    `;
    row.addEventListener("click", () => {
      closePalette();
      selectSpec(sp.slug);
    });
    el.appendChild(row);
  });
}

export function wireSpecs() {
  agentUI.wire();
  let searchTimer = null;
  listen(document.getElementById("search-input"), "input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadSpecs, 140);
  });
  listen(document.getElementById("btn-create-spec"), "click", openCreateModal);
  listen(document.getElementById("btn-empty-create"), "click", openCreateModal);
  listen(document.getElementById("btn-close-modal"), "click", closeCreateModal);
  listen(document.getElementById("btn-cancel-create"), "click", closeCreateModal);
  listen(document.getElementById("btn-launch-create"), "click", launchCreateSession);
  listen(document.querySelector("#create-modal .modal-backdrop"), "click", closeCreateModal);
  listen(document.querySelector("#palette-modal .modal-backdrop"), "click", closePalette);

  let palTimer = null;
  lifetime.signal.addEventListener("abort", () => {
    clearTimeout(searchTimer);
    clearTimeout(palTimer);
  });
  listen(document.getElementById("palette-input"), "input", (e) => {
    clearTimeout(palTimer);
    paletteQuery++;
    palTimer = setTimeout(() => queryPalette(e.target.value), 120);
  });

  listen(document.getElementById("palette-input"), "keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      paletteIndex = Math.min(paletteItems.length - 1, paletteIndex + 1);
      renderPalette();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      paletteIndex = Math.max(0, paletteIndex - 1);
      renderPalette();
    } else if (e.key === "Enter" && paletteItems[paletteIndex]) {
      e.preventDefault();
      const target = paletteItems[paletteIndex];
      closePalette();
      selectSpec(target.slug);
    }
  });
}
