/* Spec Hub Desktop Workbench — SPEC-NNN cards, project manager, auto-resume in-progress Claude sessions */

const STATUS_GROUPS = [
  { key: "draft", label: "草稿" },
  { key: "saved", label: "创建" },
  { key: "in_progress", label: "开发中" },
  { key: "archiving", label: "归档中" },
  { key: "archived", label: "归档" },
  { key: "lesson_distilling", label: "提炼中" },
  { key: "lesson", label: "教训" },
];

const state = {
  projects: [],
  selectedProject: "",
  specs: [],
  selectedSlug: null,
  selectedSpec: null,
  selectedPhaseId: null,
  showAgent: false,
  showDoc: true,
  docMode: "rendered",
  collapsedGroups: { archived: true, lesson: true },
  termPool: {},
  termResizeObserver: null,
  activeSessionId: null,
  activeTabBySpec: {},
  hostPlatform: "",
  windowsBuild: null,
  verifyModal: {
    repos: [],
    selectedProjects: new Set(),
    selectedCases: new Set(),
    requestSeq: 0,
  },
  gateModal: {
    onForce: null,
  },
  paletteItems: [],
  paletteIndex: 0,
  distillTasks: [],
  workspaceMode: "spec", // "spec" | "reviewer"
  reviewerProfile: {
    repoRoot: "",
    assets: [],
    selectedAssetId: null,
    session: null,
  },
  intake: {
    orders: [],
    daemon: { enabled: false },
  },
};

function getSpecSessions(sp) {
  if (!sp) return [];
  if (Array.isArray(sp.sessions) && sp.sessions.length > 0) return sp.sessions;
  return sp.session ? [sp.session] : [];
}

function isSideTabSession(s) {
  return !!s && (s.mode === "verify" || s.mode === "chat");
}

function getSpecMainSession(sp) {
  if (!sp) return null;
  if (sp.session && !isSideTabSession(sp.session)) return sp.session;
  return getSpecSessions(sp).find((s) => !isSideTabSession(s)) || null;
}

function getSpecSideSessions(sp) {
  return getSpecSessions(sp).filter((s) => isSideTabSession(s));
}

function upsertSpecSession(sp, sess) {
  if (!sp || !sess) return;
  if (!Array.isArray(sp.sessions)) {
    sp.sessions = sp.session ? [sp.session] : [];
  }
  const idx = sp.sessions.findIndex((s) => s.session_id === sess.session_id);
  if (idx >= 0) {
    sp.sessions[idx] = sess;
  } else if (isSideTabSession(sess)) {
    sp.sessions.push(sess);
  } else {
    const mainIdx = sp.sessions.findIndex((s) => !isSideTabSession(s));
    if (mainIdx >= 0) sp.sessions[mainIdx] = sess;
    else sp.sessions.unshift(sess);
  }
  if (!isSideTabSession(sess)) {
    sp.session = sess;
  }
}

function aggregateSpecStatus(sp) {
  const list = getSpecSessions(sp);
  if (list.length === 0) return "none";
  const statuses = list.map((s) => s.status);
  if (statuses.includes("waiting")) return "waiting";
  if (statuses.includes("running")) return "running";
  if (statuses.includes("idle")) return "idle";
  if (statuses.includes("exited")) return "exited";
  return "none";
}

function getActiveTabForSpec(sp) {
  if (!sp) return "main";
  const saved = state.activeTabBySpec[sp.slug] || sp.archive_job?.session_id;
  if (saved && saved !== "main") {
    const exists = getSpecSideSessions(sp).some((v) => v.session_id === saved);
    if (exists) return saved;
  }
  return "main";
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    const msg =
      (data && (data.error || data.detail || data.reason)) || `HTTP ${res.status}`;
    const err = new Error(msg);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

function escapeHtml(str) {
  return String(str || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function showBanner(message, level = "info") {
  const el = document.getElementById("feedback-banner");
  el.textContent = message;
  el.className = `feedback-banner ${level}`;
  el.classList.remove("hidden");
  clearTimeout(showBanner._timer);
  showBanner._timer = setTimeout(() => el.classList.add("hidden"), 5500);
}

function reportHookResults(hookResults) {
  if (!Array.isArray(hookResults) || hookResults.length === 0) return;
  const failed = hookResults.filter((r) => !r.ok);
  if (failed.length > 0) {
    showBanner(
      `Hook 警告: ${failed.map((r) => `[${r.plugin}] ${r.message}`).join("; ")}`,
      "warn"
    );
  } else {
    const msgs = hookResults
      .filter((r) => r.message)
      .map((r) => `[${r.plugin}] ${r.message}`)
      .join("; ");
    if (msgs) showBanner(msgs, "info");
  }
}

function applyPaneVisibility({ showAgent, showDoc }) {
  // Always keep at least one pane visible
  if (!showAgent && !showDoc) {
    showDoc = true;
  }
  state.showAgent = !!showAgent;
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

function isAgentDisabledForSpec(sp) {
  if (!sp) return true;
  if (sp.status === "archived" || sp.status === "done") return true;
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
    const sess = state.reviewerProfile.session;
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
    await startAgentSession({ markInProgress: false, preserveLayout: true });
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

// ── Projects & Searchable Picker ─────────────────────────────────────────

async function loadProjects({ background = false } = {}) {
  const nextProjects = await api("/api/projects");
  const changed = JSON.stringify(nextProjects) !== JSON.stringify(state.projects);
  if (background && !changed) return;

  state.projects = nextProjects;
  if (
    state.selectedProject &&
    !state.projects.some((p) => p.name === state.selectedProject)
  ) {
    state.selectedProject = "";
  }
  updateProjectPickerTrigger();

  const pickerOpen = !document.getElementById("project-picker-menu").classList.contains("hidden");
  if (!background || !pickerOpen) {
    renderProjectPickerList("");
  }
  const projModalOpen = !document.getElementById("projects-modal").classList.contains("hidden");
  if (!background || !projModalOpen) {
    renderProjectsManageList();
  }

  const createSel = document.getElementById("create-project");
  const prevVal = createSel.value;
  createSel.innerHTML = "";
  for (const p of state.projects) {
    const opt = document.createElement("option");
    opt.value = p.name;
    opt.textContent = `${p.name} — ${p.root_path}`;
    createSel.appendChild(opt);
  }
  if (prevVal && state.projects.some((p) => p.name === prevVal)) {
    createSel.value = prevVal;
  }
}

function updateProjectPickerTrigger() {
  const labelEl = document.getElementById("project-picker-label");
  const countEl = document.getElementById("project-picker-count");
  const totalSpecs = state.projects.reduce((acc, p) => acc + (p.spec_count || 0), 0);

  if (!state.selectedProject) {
    labelEl.textContent = "全部项目";
    countEl.textContent = String(totalSpecs);
  } else {
    const found = state.projects.find((p) => p.name === state.selectedProject);
    labelEl.textContent = state.selectedProject;
    countEl.textContent = String(found ? found.spec_count : 0);
  }
}

function renderProjectPickerList(filterText) {
  const listEl = document.getElementById("project-picker-list");
  listEl.innerHTML = "";
  const kw = (filterText || "").trim().toLowerCase();
  const totalSpecs = state.projects.reduce((acc, p) => acc + (p.spec_count || 0), 0);

  if (!kw || "全部项目".includes(kw) || "all".includes(kw)) {
    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = "picker-option" + (!state.selectedProject ? " active" : "");
    allBtn.innerHTML = `
      <span class="picker-option-name">全部项目</span>
      <span class="picker-option-count">${totalSpecs}</span>
    `;
    allBtn.addEventListener("click", () => selectProjectFilter(""));
    listEl.appendChild(allBtn);
  }

  const matched = state.projects.filter(
    (p) => !kw || p.name.toLowerCase().includes(kw) || p.root_path.toLowerCase().includes(kw)
  );
  if (matched.length === 0) {
    listEl.innerHTML += '<div class="muted" style="padding:10px">无匹配项目</div>';
    return;
  }
  for (const p of matched) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "picker-option" + (state.selectedProject === p.name ? " active" : "");
    btn.innerHTML = `
      <span class="picker-option-name">${escapeHtml(p.name)}</span>
      <span class="picker-option-count">${p.spec_count}</span>
    `;
    btn.addEventListener("click", () => selectProjectFilter(p.name));
    listEl.appendChild(btn);
  }
}

function selectProjectFilter(projectName) {
  state.selectedProject = projectName;
  updateProjectPickerTrigger();
  closeProjectPicker();
  loadSpecs();
}

function toggleProjectPicker() {
  const menu = document.getElementById("project-picker-menu");
  const trigger = document.getElementById("project-picker-trigger");
  if (!menu.classList.contains("hidden")) {
    closeProjectPicker();
  } else {
    menu.classList.remove("hidden");
    trigger.classList.add("open");
    trigger.setAttribute("aria-expanded", "true");
    const input = document.getElementById("project-filter-input");
    input.value = "";
    renderProjectPickerList("");
    input.focus();
  }
}

function closeProjectPicker() {
  const menu = document.getElementById("project-picker-menu");
  const trigger = document.getElementById("project-picker-trigger");
  menu.classList.add("hidden");
  trigger.classList.remove("open");
  trigger.setAttribute("aria-expanded", "false");
}

// ── Plugin Management Modal ──────────────────────────────────────────────

async function openPluginsModal() {
  document.getElementById("plugins-modal").classList.remove("hidden");
  await loadAndRenderPlugins();
}

function closePluginsModal() {
  document.getElementById("plugins-modal").classList.add("hidden");
}

async function loadAndRenderPlugins() {
  const listEl = document.getElementById("plugins-manage-list");
  const plugins = await api("/api/plugins");
  listEl.innerHTML = "";
  if (plugins.length === 0) {
    listEl.innerHTML = '<div class="muted">暂无已安装插件</div>';
    return;
  }
  for (const p of plugins) {
    const row = document.createElement("div");
    row.className = "proj-manage-item";

    const info = document.createElement("div");
    info.className = "proj-manage-info";
    info.innerHTML = `
      <div class="proj-manage-name">${escapeHtml(p.name)}</div>
      <div class="proj-manage-path" title="${escapeHtml(p.description || p.path)}">${escapeHtml(p.description || p.path)}</div>
    `;

    const actions = document.createElement("div");
    actions.className = "proj-manage-actions";

    const toggleBtn = document.createElement("button");
    toggleBtn.className = "btn btn-ghost btn-sm";
    toggleBtn.textContent = p.enabled ? "停用" : "启用";
    toggleBtn.addEventListener("click", async () => {
      try {
        await api(
          `/api/plugins/${encodeURIComponent(p.name)}/${p.enabled ? "disable" : "enable"}`,
          { method: "POST" }
        );
        await loadAndRenderPlugins();
      } catch (err) {
        showBanner(err.message, "error");
      }
    });

    const delBtn = document.createElement("button");
    delBtn.className = "btn btn-danger btn-sm";
    delBtn.textContent = "卸载";
    delBtn.addEventListener("click", () => {
      openGateModal({
        title: "卸载插件",
        subtitle: `确定卸载插件「${p.name}」？`,
        issues: [],
        forceLabel: "卸载",
        onForce: async () => {
          try {
            await api(`/api/plugins/${encodeURIComponent(p.name)}`, { method: "DELETE" });
            await loadAndRenderPlugins();
          } catch (err) {
            showBanner(err.message, "error");
          }
        },
      });
    });

    actions.appendChild(toggleBtn);
    actions.appendChild(delBtn);
    row.appendChild(info);
    row.appendChild(actions);
    listEl.appendChild(row);
  }
}

async function handleInstallPlugin() {
  const srcEl = document.getElementById("new-plugin-source");
  const projEl = document.getElementById("new-plugin-projects");
  const source = srcEl.value.trim();
  if (!source) {
    showBanner("请输入插件本地路径或 Git URL", "warn");
    return;
  }
  const projects = projEl.value
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  try {
    await api("/api/plugins/install", {
      method: "POST",
      body: JSON.stringify({ source, projects: projects.length ? projects : null }),
    });
    srcEl.value = "";
    projEl.value = "";
    await loadAndRenderPlugins();
    showBanner("插件安装成功（已热生效）", "info");
  } catch (err) {
    showBanner(err.message, "error");
  }
}

// ── Project Management Modal ─────────────────────────────────────────────

function openProjectsModal() {
  renderProjectsManageList();
  document.getElementById("projects-modal").classList.remove("hidden");
}

function closeProjectsModal() {
  document.getElementById("projects-modal").classList.add("hidden");
}

function renderProjectsManageList() {
  const listEl = document.getElementById("projects-manage-list");
  if (!listEl) return;
  listEl.innerHTML = "";
  if (state.projects.length === 0) {
    listEl.innerHTML = '<div class="muted">暂无已注册项目</div>';
    return;
  }
  for (const p of state.projects) {
    const row = document.createElement("div");
    row.className = "proj-manage-item";

    const info = document.createElement("div");
    info.className = "proj-manage-info";
    info.innerHTML = `
      <div class="proj-manage-name">${escapeHtml(p.name)}</div>
      <div class="proj-manage-path" title="${escapeHtml(p.root_path)}">${escapeHtml(p.root_path)}</div>
    `;

    const actions = document.createElement("div");
    actions.className = "proj-manage-actions";

    const renameBtn = document.createElement("button");
    renameBtn.className = "btn btn-ghost btn-sm";
    renameBtn.textContent = "重命名";
    renameBtn.addEventListener("click", () => {
      openGateModal({
        title: "重命名项目",
        subtitle: `原名称：${p.name}`,
        issues: [],
        inputValue: p.name,
        inputPlaceholder: "输入新的项目名称",
        forceLabel: "保存",
        forceVariant: "primary",
        onForce: async (nextName) => {
          const trimmed = (nextName || "").trim();
          if (!trimmed || trimmed === p.name) return;
          try {
            await api(`/api/projects/${encodeURIComponent(p.name)}`, {
              method: "PATCH",
              body: JSON.stringify({ name: trimmed }),
            });
            if (state.selectedProject === p.name) {
              state.selectedProject = trimmed;
            }
            if (state.selectedSpec && state.selectedSpec.project === p.name) {
              state.selectedSpec.project = trimmed;
            }
            await loadProjects();
            await loadSpecs();
            showBanner(`项目已重命名为「${trimmed}」`, "info");
          } catch (err) {
            showBanner(err.message, "error");
          }
        },
      });
    });

    const delBtn = document.createElement("button");
    delBtn.className = "btn btn-danger btn-sm";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", () => {
      openGateModal({
        title: "移除项目",
        subtitle: `确定从 Spec Hub 中移除项目「${p.name}」及其 ${p.spec_count} 条索引记录？（不会删除磁盘源码和文档）`,
        issues: [],
        forceLabel: "移除",
        onForce: async () => {
          try {
            const projectSessionIds = new Set();
            for (const s of state.specs) {
              for (const sess of getSpecSessions(s)) {
                if ((s.project === p.name || sess.project === p.name) && sess.session_id) {
                  projectSessionIds.add(sess.session_id);
                }
              }
            }
            if (state.selectedSpec) {
              for (const sess of getSpecSessions(state.selectedSpec)) {
                if ((state.selectedSpec.project === p.name || sess.project === p.name) && sess.session_id) {
                  projectSessionIds.add(sess.session_id);
                }
              }
            }
            await api(`/api/projects/${encodeURIComponent(p.name)}`, { method: "DELETE" });
            for (const sid of projectSessionIds) {
              disposeTerminal(sid);
            }
            if (state.selectedSpec && state.selectedSpec.project === p.name) {
              state.selectedSlug = null;
              state.selectedSpec = null;
              detachTerminal();
              renderWorkspace();
            }
            await loadProjects();
            await loadSpecs();
          } catch (err) {
            showBanner(err.message, "error");
          }
        },
      });
    });

    actions.appendChild(renameBtn);
    actions.appendChild(delBtn);
    row.appendChild(info);
    row.appendChild(actions);
    listEl.appendChild(row);
  }
}

function deriveProjectNameFromPath(rawPath) {
  const cleaned = String(rawPath || "").trim().replace(/[\\/]+$/, "");
  if (!cleaned) return "";
  const parts = cleaned.split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : "";
}

function syncDerivedProjectName() {
  const pathEl = document.getElementById("new-proj-path");
  const nameEl = document.getElementById("new-proj-name");
  if (!pathEl || !nameEl) return;
  const derived = deriveProjectNameFromPath(pathEl.value);
  if (!nameEl.value.trim() || nameEl.dataset.autoDerived === "1") {
    nameEl.value = derived;
    nameEl.dataset.autoDerived = derived ? "1" : "";
  }
}

async function handlePickProjectDir() {
  const pathEl = document.getElementById("new-proj-path");
  const nameEl = document.getElementById("new-proj-name");
  try {
    const res = await api("/api/pick-directory", { method: "POST" });
    if (res && res.path) {
      pathEl.value = res.path;
      syncDerivedProjectName();
      nameEl.focus();
      nameEl.select();
    }
  } catch (err) {
    showBanner(err.message, "error");
  }
}

async function handleAddProject() {
  const nameEl = document.getElementById("new-proj-name");
  const pathEl = document.getElementById("new-proj-path");
  const rootPath = pathEl.value.trim();
  const name = nameEl.value.trim() || deriveProjectNameFromPath(rootPath);
  if (!rootPath || !name) {
    showBanner("请选择或输入项目根目录路径", "warn");
    return;
  }
  try {
    const created = await api("/api/projects", {
      method: "POST",
      body: JSON.stringify({ name, root_path: rootPath }),
    });
    const projName = (created && created.name) || name;
    let importedCount = 0;
    try {
      const imp = await api(`/api/projects/${encodeURIComponent(projName)}/import-specs`, {
        method: "POST",
      });
      importedCount = (imp && imp.count) || 0;
    } catch {}
    nameEl.value = "";
    nameEl.dataset.autoDerived = "";
    pathEl.value = "";
    await loadProjects();
    await loadSpecs();
    showBanner(
      importedCount > 0
        ? `已添加项目「${projName}」并自动导入 ${importedCount} 条 Spec`
        : `已添加项目「${projName}」`,
      "info"
    );
  } catch (err) {
    showBanner(err.message, "error");
  }
}

// ── Specs List (Neat 2-Line Cards: [SPEC-NNN] Title / Project · Date) ────

async function loadSpecs({ syncSelected = false } = {}) {
  const q = document.getElementById("search-input").value.trim();
  const params = new URLSearchParams();
  params.set("kind", "all");
  if (state.selectedProject) params.set("project", state.selectedProject);
  if (q) params.set("q", q);
  const specsRes = await api(`/api/specs?${params.toString()}`);
  state.specs = specsRes;

  const activeCount = state.specs.reduce(
    (sum, s) => sum + getSpecSessions(s).filter((sess) => sess.status !== "exited").length,
    0
  );
  const dot = document.getElementById("active-sessions-dot");
  dot.className = "status-dot " + (activeCount > 0 ? "dot-running" : "dot-none");
  document.getElementById("active-sessions-text").textContent = `${activeCount} 个活跃会话`;

  renderSpecGroups();
  if (syncSelected) {
    await refreshSelectedSpec();
  }
}

let isSyncingAll = false;
let idleSyncTimer = null;

async function syncAllData({ refreshProjects = false } = {}) {
  if (isSyncingAll) return;
  isSyncingAll = true;
  try {
    if (refreshProjects) {
      await loadProjects({ background: true });
    }
    await loadSpecs({ syncSelected: state.workspaceMode === "spec" });
    if (state.workspaceMode === "reviewer") {
      await refreshReviewerProfile({ preserveScroll: true });
    }
  } catch {
    // Background polling failures are silent so active work is never interrupted
  } finally {
    isSyncingAll = false;
  }
}

function scheduleIdleSync() {
  if (idleSyncTimer) clearTimeout(idleSyncTimer);
  idleSyncTimer = setTimeout(() => {
    idleSyncTimer = null;
    syncAllData();
  }, 250);
}

function renderSpecGroups() {
  const container = document.getElementById("spec-groups");
  container.innerHTML = "";
  const isSearching = document.getElementById("search-input").value.trim().length > 0;

  for (const grp of STATUS_GROUPS) {
    // Separate LESSON items into "提炼中" (draft/in_progress) and "教训" (saved/done/archived)
    const items = state.specs.filter((s) => {
      if (s.archive_job) return grp.key === "archiving";
      if (grp.key === "lesson_distilling") {
        return s.kind === "lesson" && (s.status === "draft" || s.status === "in_progress");
      }
      if (grp.key === "lesson") {
        return s.kind === "lesson" && s.status === "saved";
      }
      if (s.kind === "lesson") {
        return grp.key === "archived" && (s.status === "archived" || s.status === "done");
      }
      return grp.key === "archived"
        ? s.status === "archived" || s.status === "done"
        : s.status === grp.key;
    });
    const block = document.createElement("div");
    block.className = "group-block";

    const collapsed = isSearching ? false : !!state.collapsedGroups[grp.key];
    const header = document.createElement("div");
    header.className = `group-header group-${grp.key}`;
    header.innerHTML = `
      <span class="group-title-left"><span>${collapsed ? "▸" : "▾"}</span><span>${grp.label}</span></span>
      <span class="group-count">${items.length}</span>
    `;
    header.addEventListener("click", () => {
      state.collapsedGroups[grp.key] = !state.collapsedGroups[grp.key];
      renderSpecGroups();
    });
    block.appendChild(header);

    if (!collapsed && items.length > 0) {
      const list = document.createElement("div");
      list.className = "group-list";

      for (const sp of items) {
        const card = document.createElement("div");
        card.className = "spec-card" + (sp.slug === state.selectedSlug ? " active" : "");
        card.dataset.slug = sp.slug;
        card.title = `${sp.code} ${sp.title}`;
        card.addEventListener("click", () => selectSpec(sp.slug));

        const sessStatus = aggregateSpecStatus(sp);
        const liveSideCount = getSpecSideSessions(sp).filter(
          (v) => v.status !== "exited"
        ).length;
        const dotTitle =
          liveSideCount > 0
            ? `会话状态: ${sessStatus}（含 ${liveSideCount} 个扩展页签）`
            : `Agent 会话: ${sessStatus}`;
        const row1 = document.createElement("div");
        row1.className = "spec-card-row1";
        row1.innerHTML = `
          <span class="spec-code">${escapeHtml(sp.code)}</span>
          <span class="spec-card-title">${escapeHtml(sp.title)}</span>
          <span class="status-dot dot-${sessStatus}" title="${escapeHtml(dotTitle)}"></span>
        `;
        card.appendChild(row1);

        const dateText = archiveLabel(sp) || (sp.doc_date || sp.created_at || "").slice(0, 10);
        const row2 = document.createElement("div");
        row2.className = "spec-card-row2";
        row2.innerHTML = `
          <span class="spec-card-proj">${escapeHtml(sp.project)}</span>
          <span class="spec-card-date">${escapeHtml(dateText)}</span>
        `;
        card.appendChild(row2);

        if (isSearching && sp.snippet) {
          const snip = document.createElement("div");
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
}

// ── Select Spec & State-Driven Claude Lifecycle ──────────────────────────

async function restoreVerifySessionsForSpec(sp, { showAgentIfRestored = false } = {}) {
  if (!sp || sp.kind === "lesson" || sp.status === "archived" || sp.status === "done") return 0;
  if (!sp.resumable_verify_count) return 0;
  try {
    const dims = estimateTerminalDims();
    const res = await api(
      `/api/specs/${encodeURIComponent(sp.slug)}/verify-sessions/restore`,
      {
        method: "POST",
        body: JSON.stringify({ ...dims }),
      }
    );
    const restored = (res && Array.isArray(res.sessions) ? res.sessions : []);
    if (restored.length === 0) return 0;
    if (state.selectedSlug === sp.slug && state.selectedSpec) {
      for (const s of restored) {
        upsertSpecSession(state.selectedSpec, s);
      }
      state.selectedSpec.resumable_verify_count = 0;
      renderTerminalTabs();
      if (showAgentIfRestored && !state.showAgent) {
        state.activeTabBySpec[sp.slug] = restored[0].session_id;
        renderTerminalTabs();
        applyPaneVisibility({ showAgent: true, showDoc: sp.status !== "in_progress" });
        attachTerminal(restored[0].session_id);
      }
    }
    return restored.length;
  } catch (err) {
    showBanner(`自动恢复验证会话失败: ${err.message}`, "warn");
    return 0;
  }
}

async function selectSpec(slug) {
  state.workspaceMode = "spec";
  const reviewerBtn = document.getElementById("btn-reviewer-profile");
  if (reviewerBtn) reviewerBtn.classList.remove("active");
  const assetSelect = document.getElementById("reviewer-asset-select");
  if (assetSelect) assetSelect.classList.add("hidden");

  state.selectedSlug = slug;
  state.selectedPhaseId = null;
  const sp = await api(`/api/specs/${encodeURIComponent(slug)}`);
  state.selectedSpec = sp;
  renderSpecGroups();
  renderWorkspace();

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
        const sess = await api(`/api/specs/${encodeURIComponent(sp.slug)}/session`, {
          method: "POST",
          body: JSON.stringify({ resume: true, ...dims }),
        });
        if (state.workspaceMode === "spec" && state.selectedSlug === sp.slug) {
          upsertSpecSession(state.selectedSpec, sess);
          state.activeTabBySpec[sp.slug] = "main";
          renderTerminalTabs();
          applyPaneVisibility({ showAgent: true, showDoc: isDraft || isLesson });
          attachTerminal(sess.session_id);
          restoredMain = isDraft || isLesson ? !!sess.resumed : true;
        }
      } catch (err) {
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

  // Restore any unclosed Verify tabs that were running before workbench shutdown
  const restoredVerifyCount = sp.archive_job ? 0 : await restoreVerifySessionsForSpec(sp, {
    showAgentIfRestored: !hasLiveSession && !restoredMain,
  });

  if (state.selectedSlug === sp.slug) {
    if (restoredMain && restoredVerifyCount > 0) {
      showBanner(
        `已自动恢复 ${sp.code} 的主会话与 ${restoredVerifyCount} 个验证会话`,
        "info"
      );
    } else if (restoredMain) {
      showBanner(
        sp.status === "draft"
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

let lastRenderedDocSlug = null;
let lastRenderedDocContent = null;
let lastRenderedDocDiff = null;

function renderDocDiff(diffText) {
  const diffEl = document.getElementById("doc-diff");
  if (!diffEl) return;
  diffEl.innerHTML = "";
  const text = (diffText || "").trimEnd();
  if (!text) return;
  const frag = document.createDocumentFragment();
  for (const line of text.split("\n")) {
    const div = document.createElement("div");
    let cls = "doc-diff-line";
    if (line.startsWith("@@")) {
      cls += " hunk";
    } else if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff ") || line.startsWith("index ")) {
      cls += " meta";
    } else if (line.startsWith("+")) {
      cls += " add";
    } else if (line.startsWith("-")) {
      cls += " del";
    }
    div.className = cls;
    div.textContent = line || " ";
    frag.appendChild(div);
  }
  diffEl.appendChild(frag);
}

function renderMarkdown(mdText, { preserveScroll = false, slug = null, diff = "" } = {}) {
  const renderedEl = document.getElementById("doc-rendered");
  const rawEl = document.getElementById("doc-raw");
  const diffEl = document.getElementById("doc-diff");
  const text = mdText || "";
  const diffText = (diff || "").trim();
  const hasDiff = diffText.length > 0;
  const diffBtn = document.getElementById("btn-doc-diff");
  if (diffBtn) diffBtn.classList.toggle("hidden", !hasDiff);
  if (!hasDiff && state.docMode === "diff") {
    state.docMode = "rendered";
  }

  if (
    preserveScroll &&
    slug === lastRenderedDocSlug &&
    text === lastRenderedDocContent &&
    diffText === lastRenderedDocDiff
  ) {
    applyDocMode();
    return;
  }

  const prevRenderedScroll = preserveScroll ? renderedEl.scrollTop : 0;
  const prevRawScroll = preserveScroll ? rawEl.scrollTop : 0;
  const prevDiffScroll = preserveScroll && diffEl ? diffEl.scrollTop : 0;

  rawEl.textContent = text;
  if (window.marked && typeof window.marked.parse === "function") {
    renderedEl.innerHTML = window.marked.parse(text, { gfm: true, breaks: false });
  } else {
    renderedEl.textContent = text;
  }
  renderDocDiff(diffText);
  lastRenderedDocSlug = slug;
  lastRenderedDocContent = text;
  lastRenderedDocDiff = diffText;
  applyDocMode();

  if (preserveScroll) {
    renderedEl.scrollTop = prevRenderedScroll;
    rawEl.scrollTop = prevRawScroll;
    if (diffEl) diffEl.scrollTop = prevDiffScroll;
  }
}

function applyDocMode() {
  const renderedEl = document.getElementById("doc-rendered");
  const rawEl = document.getElementById("doc-raw");
  const diffEl = document.getElementById("doc-diff");
  const diffBtn = document.getElementById("btn-doc-diff");
  const hasDiff = !!(diffBtn && !diffBtn.classList.contains("hidden"));
  if (state.docMode === "diff" && !hasDiff) {
    state.docMode = "rendered";
  }
  const mode = state.docMode || "rendered";
  renderedEl.classList.toggle("hidden", mode !== "rendered");
  rawEl.classList.toggle("hidden", mode !== "raw");
  if (diffEl) diffEl.classList.toggle("hidden", mode !== "diff");
  document.getElementById("btn-doc-rendered").classList.toggle("active", mode === "rendered");
  document.getElementById("btn-doc-raw").classList.toggle("active", mode === "raw");
  if (diffBtn) diffBtn.classList.toggle("active", mode === "diff");
}

function renderWorkspaceMetadataAndDoc(sp, { preserveScroll = false } = {}) {
  document.getElementById("ws-code").textContent = sp.code;
  document.getElementById("btn-open-dir").title = `打开项目目录：${sp.project_root_path}`;

  // Stage-specific primary button in topbar:
  //   draft -> 保存 (+ 强制归档) | saved -> 开始执行 (+ 强制归档) | in_progress -> 归档 | archived -> none
  const isLesson = sp.kind === "lesson";
  const stageBtn = document.getElementById("btn-stage-action");
  stageBtn.disabled = ["reviewing", "publishing"].includes(sp.archive_job?.state);
  const quickArchiveBtn = document.getElementById("btn-quick-archive");
  if (isLesson) {
    stageBtn.className = "btn btn-primary hidden";
    stageBtn.dataset.action = "";
    if (sp.status === "draft" || sp.status === "in_progress") {
      quickArchiveBtn.textContent = "丢弃";
      quickArchiveBtn.title = "物理删除此提炼中的教训";
      quickArchiveBtn.classList.remove("hidden");
    } else {
      quickArchiveBtn.classList.add("hidden");
    }
  } else if (sp.status === "draft") {
    stageBtn.textContent = "保存";
    stageBtn.className = "btn btn-primary";
    stageBtn.dataset.action = "save";
    quickArchiveBtn.textContent = "强制归档";
    quickArchiveBtn.title = "跳过归档门禁直接归档此 Spec";
    quickArchiveBtn.classList.remove("hidden");
  } else if (sp.status === "saved") {
    stageBtn.textContent = "开始执行";
    stageBtn.className = "btn btn-primary";
    stageBtn.dataset.action = "implement";
    quickArchiveBtn.textContent = "强制归档";
    quickArchiveBtn.title = "跳过归档门禁直接归档此 Spec";
    quickArchiveBtn.classList.remove("hidden");
  } else if (sp.status === "in_progress") {
    stageBtn.textContent = sp.archive_job?.state === "paused" ? "继续归档" : archiveLabel(sp) || "归档";
    stageBtn.className = "btn btn-primary";
    stageBtn.dataset.action = "archive";
    quickArchiveBtn.classList.add("hidden");
  } else {
    stageBtn.className = "btn btn-primary hidden";
    stageBtn.dataset.action = "";
    quickArchiveBtn.classList.add("hidden");
  }

  const linksEl = document.getElementById("ws-ext-links");
  linksEl.innerHTML = "";
  for (const lnk of sp.ext_links || []) {
    const a = document.createElement("a");
    a.className = "ext-link-badge";
    a.href = lnk.url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = lnk.label || lnk.url;
    linksEl.appendChild(a);
  }

  renderMarkdown(sp.content || "", { preserveScroll, slug: sp.slug, diff: sp.diff || "" });
  renderPhasesBar(sp);

  const hideAgentActions = isAgentDisabledForSpec(sp);
  const agentToggleBtn = document.getElementById("btn-toggle-agent");
  if (agentToggleBtn) agentToggleBtn.classList.toggle("hidden", hideAgentActions);
}

function specSummaryChanged(cur, summary) {
  if (!cur || !summary) return true;
  if (
    cur.file_mtime_ns !== summary.file_mtime_ns ||
    cur.updated_at !== summary.updated_at ||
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
  if (JSON.stringify(cur.workflow || null) !== JSON.stringify(summary.workflow || null)) {
    return true;
  }
  return false;
}

async function refreshSelectedSpec() {
  const slug = state.selectedSlug;
  const cur = state.selectedSpec;
  if (!slug || !cur || cur.slug !== slug) return;

  const summary = state.specs.find((s) => s.slug === slug);
  if (!summary) return;
  if (!specSummaryChanged(cur, summary)) {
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
      renderTerminalTabs();
    }
    return;
  }

  const fresh = await api(`/api/specs/${encodeURIComponent(slug)}`);
  if (state.selectedSlug !== slug) return;

  // Auto-advance the marked phase once the previously marked phase completes
  const prevPhases = cur.phases || [];
  const nextPhases = fresh.phases || [];
  if (state.selectedPhaseId) {
    const prevTarget = prevPhases.find((p) => p.id === state.selectedPhaseId);
    const nextTarget = nextPhases.find((p) => p.id === state.selectedPhaseId);
    if (!nextTarget || (nextTarget.completed && (!prevTarget || !prevTarget.completed))) {
      state.selectedPhaseId = null;
    }
  }

  state.selectedSpec = fresh;
  if (cur.archive_job && fresh.status === "archived") {
    const release = fresh.ext_data?.release;
    const label = release?.tag || release?.commit?.slice(0, 8);
    showBanner(label ? fresh.code + " 已发布并归档 · " + label : fresh.code + " 已归档");
    delete state.activeTabBySpec[slug];
    renderWorkspace();
    return;
  }
  renderWorkspaceMetadataAndDoc(fresh, { preserveScroll: true });
  renderTerminalTabs();
}

function renderWorkspace() {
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

function renderPhasesBar(sp) {
  const barEl = document.getElementById("phases-bar");
  const stepperEl = document.getElementById("phases-stepper");
  stepperEl.innerHTML = "";
  if (!sp) {
    barEl.classList.add("hidden");
    return;
  }
  barEl.classList.remove("hidden");

  const wf = sp.workflow || {};
  const kindVal = sp.kind || wf.kind || "spec";
  const statusVal = sp.status || wf.status || "draft";
  const wfVal = wf.wf || (kindVal === "lesson" ? "L1" : statusVal === "draft" ? "S1" : "-");
  const taskBase = wf.task || "pending";
  const taskVal =
    taskBase === "review" && (wf.max_rounds || 0) > 0
      ? `review ${wf.review_round || 1}/${wf.max_rounds}`
      : taskBase;
  const sessVal = aggregateSpecStatus(sp) || "none";

  const left = document.createElement("div");
  left.className = "wf-status-pills";
  left.dataset.wf = wfVal;
  left.dataset.task = taskBase;

  const pills = [
    { key: "kind", val: kindVal },
    { key: "status", val: statusVal },
    { key: "wf", val: wfVal },
    { key: "task", val: taskVal, cls: `wf-pill-task-${taskBase}` },
    { key: "session", val: sessVal, cls: `wf-pill-sess-${sessVal}` },
  ];
  for (const item of pills) {
    const el = document.createElement("span");
    el.className = "wf-pill" + (item.cls ? ` ${item.cls}` : "");
    el.dataset.field = item.key;
    el.dataset.value = item.val;
    el.textContent = `${item.key}:${item.val}`;
    if (item.key === "task" && (wf.gate_reason || wf.last_message)) {
      el.title = wf.gate_reason || wf.last_message;
    }
    left.appendChild(el);
  }
  const gateFailed =
    taskBase === "escalated" || taskBase === "max_rounds" || taskBase === "interrupted";
  const gateHint = sp.archive_job?.error || wf.gate_reason || (gateFailed ? wf.last_message : "");
  if (gateHint) {
    const note = document.createElement("span");
    note.className = gateFailed ? "wf-gate-note wf-gate-note-warn" : "wf-gate-note";
    note.textContent = gateHint;
    note.title = wf.last_next_cmd ? `${gateHint}\nNEXT_CMD: ${wf.last_next_cmd}` : gateHint;
    left.appendChild(note);
  }
  stepperEl.appendChild(left);

  // When a Spec has phases, keep phase selector + "执行 Pk" action on the right
  if (kindVal === "spec" && Array.isArray(sp.phases) && sp.phases.length > 0) {
    const right = document.createElement("div");
    right.className = "stepper-track";

    const activePhaseObj =
      wf.wf && wf.task !== "passed" ? sp.phases.find((p) => p.id === wf.wf) : null;
    const autoCurrent =
      activePhaseObj ||
      sp.phases.find((p) => !p.completed) ||
      sp.phases[sp.phases.length - 1];
    const currentId = state.selectedPhaseId || autoCurrent.id;
    const currentPhase = sp.phases.find((p) => p.id === currentId) || autoCurrent;

    for (const ph of sp.phases) {
      const node = document.createElement("button");
      node.type = "button";
      const isActiveWf = wf.wf === ph.id;
      const isSelected = ph.id === currentPhase.id;
      node.className =
        "step-node" +
        (ph.completed ? " done" : "") +
        (isSelected ? " current" : "");
      node.dataset.phaseId = ph.id;
      if (isActiveWf) node.dataset.wfTask = taskBase;
      node.title = `${ph.id}${ph.title ? "：" + ph.title : ""} (${ph.done}/${ph.total})`;
      node.innerHTML = `<span class="step-dot"></span><span>${escapeHtml(ph.id)}</span>`;
      node.addEventListener("click", () => {
        state.selectedPhaseId = ph.id;
        renderPhasesBar(state.selectedSpec);
      });
      right.appendChild(node);
    }

    if (statusVal === "in_progress") {
      const goBtn = document.createElement("button");
      goBtn.type = "button";
      goBtn.className = "btn btn-ghost btn-sm";
      goBtn.textContent = `执行 ${currentPhase.id}`;
      goBtn.addEventListener("click", () => {
        goBtn.blur();
        dispatchPhaseToAgent(currentPhase.id);
      });
      right.appendChild(goBtn);
    }
    stepperEl.appendChild(right);
  }
}

// ── Agent Execution & Resume ────────────────────────────────────────────

async function startAgentSession({ markInProgress, preserveLayout = false, fresh = false }) {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  try {
    if (markInProgress && (sp.status === "draft" || sp.status === "saved")) {
      const updated = await api(`/api/specs/${encodeURIComponent(sp.slug)}/status`, {
        method: "POST",
        body: JSON.stringify({ status: "in_progress" }),
      });
      reportHookResults(updated.hook_results);
      sp.status = updated.status;
    }

    const firstPending =
      markInProgress && !sp.codex_thread_id && !sp.claude_session_id
        ? (sp.phases || []).find((p) => !p.completed)
        : null;

    const shouldResume = !fresh && sp.status !== "archived" && sp.status !== "done";
    const dims = estimateTerminalDims();
    const sess = await api(`/api/specs/${encodeURIComponent(sp.slug)}/session`, {
      method: "POST",
      body: JSON.stringify({
        phase: firstPending ? firstPending.id : null,
        resume: shouldResume,
        ...dims,
      }),
    });
    upsertSpecSession(sp, sess);
    state.activeTabBySpec[sp.slug] = "main";
    if (sess.claude_session_id) sp.claude_session_id = sess.claude_session_id;
    if (sess.thread_id) sp.codex_thread_id = sess.thread_id;
    if (preserveLayout) {
      renderTerminalTabs();
      applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
      attachTerminal(sess.session_id);
    } else {
      renderWorkspace();
    }
    if (sess.resumed) {
      showBanner(`已恢复 ${sp.code} 上次的 Agent 会话`, "info");
    } else if (markInProgress) {
      showBanner(`已开始执行 ${sp.code}（进入开发中）`, "info");
    }
    await loadSpecs();
  } catch (err) {
    showBanner(err.message, "error");
  }
}

const TEMPLATE_PLACEHOLDER_PATTERNS = [
  { re: /<3~5 句话说清/, label: "「目标」仍包含默认模板占位符" },
  { re: /<核心范围>/, label: "「边界与契约」仍包含默认模板占位符 <核心范围>" },
  { re: /<高层架构、数据流或关键取舍/, label: "「方案概览」仍包含默认模板占位符" },
  { re: /<阶段名称>/, label: "阶段标题仍包含默认模板占位符 <阶段名称>" },
  { re: /<具体动作>/, label: "阶段 TODO 仍包含默认模板占位符 <具体动作>" },
];

function checkSaveGate(sp) {
  const issues = [];
  const phases = Array.isArray(sp.phases) ? sp.phases : [];
  if (phases.length === 0) {
    issues.push("文档中未包含任何阶段章节（如 ### P1：...），保存后顶部将无阶段进度栏。");
  } else {
    const emptyPhases = phases.filter((p) => (p.total || 0) === 0);
    if (emptyPhases.length > 0) {
      issues.push(
        `以下阶段缺少可执行 TODO：${emptyPhases.map((p) => p.id).join("、")}。`
      );
    }
  }
  const content = sp.content || "";
  for (const item of TEMPLATE_PLACEHOLDER_PATTERNS) {
    if (item.re.test(content)) {
      issues.push(item.label + "。");
    }
  }
  return issues;
}

function checkArchiveGate(sp) {
  const issues = [];
  const phases = Array.isArray(sp.phases) ? sp.phases : [];
  if (phases.length === 0) {
    issues.push("文档中未定义任何阶段（P1/P2/...），无法核验阶段完成度。");
    return issues;
  }
  for (const p of phases) {
    const done = p.done || 0;
    const total = p.total || 0;
    if (total === 0) {
      issues.push(`阶段 ${p.id}（${p.title || "未命名"}）没有可执行 TODO。`);
    } else if (done < total) {
      issues.push(`阶段 ${p.id}（${p.title || "未命名"}）尚未完成：${done}/${total}。`);
    }
  }
  return issues;
}

function openGateModal({
  title,
  subtitle,
  issues = [],
  forceLabel = "确认",
  forceVariant = "danger",
  inputValue = null,
  inputPlaceholder = "",
  onForce,
}) {
  document.getElementById("gate-modal-title").textContent = title;
  document.getElementById("gate-modal-sub").textContent = subtitle || "";
  const listEl = document.getElementById("gate-issues-list");
  listEl.innerHTML = "";
  const items = Array.isArray(issues) ? issues : [];
  listEl.classList.toggle("hidden", items.length === 0);
  for (const msg of items) {
    const li = document.createElement("li");
    li.textContent = msg;
    listEl.appendChild(li);
  }
  const inputWrap = document.getElementById("gate-input-wrap");
  const inputEl = document.getElementById("gate-input");
  const hasInput = inputValue !== null;
  if (inputWrap && inputEl) {
    inputWrap.classList.toggle("hidden", !hasInput);
    inputEl.value = hasInput ? String(inputValue) : "";
    inputEl.placeholder = inputPlaceholder || "";
  }
  const modalBody = document.querySelector("#gate-modal .modal-body");
  if (modalBody) {
    modalBody.classList.toggle("hidden", items.length === 0 && !hasInput);
  }
  document.getElementById("archive-policy").classList.add("hidden");
  document.getElementById("btn-archive-only").classList.add("hidden");
  const forceBtn = document.getElementById("btn-force-gate");
  forceBtn.textContent = forceLabel;
  forceBtn.className = `btn btn-${forceVariant === "primary" ? "primary" : "danger"}`;
  forceBtn.disabled = false;
  state.gateModal.onForce = onForce;
  document.getElementById("gate-modal").classList.remove("hidden");
  if (hasInput && inputEl) {
    setTimeout(() => {
      inputEl.focus();
      inputEl.select();
    }, 20);
  }
}

function closeGateModal() {
  state.gateModal.onForce = null;
  document.getElementById("gate-modal").classList.add("hidden");
}

async function confirmForceGate() {
  const fn = state.gateModal.onForce;
  const inputWrap = document.getElementById("gate-input-wrap");
  const inputEl = document.getElementById("gate-input");
  const val = inputWrap && !inputWrap.classList.contains("hidden") && inputEl ? inputEl.value : undefined;
  closeGateModal();
  if (typeof fn === "function") {
    await fn(val);
  }
}

window.__showCloseConfirmModal = function showCloseConfirmModal(activeItems) {
  openGateModal({
    title: "确认关闭 Spec Hub",
    subtitle: "当前仍有进行中的任务，关闭后下次打开会自动恢复（resume）对应会话。",
    issues: Array.isArray(activeItems) ? activeItems : [],
    forceLabel: "确认关闭",
    forceVariant: "danger",
    onForce: async () => {
      await api("/api/app/confirm-close", { method: "POST" });
    },
  });
};

async function executeSaveSpec(sp) {
  try {
    const res = await api(`/api/specs/${encodeURIComponent(sp.slug)}/status`, {
      method: "POST",
      body: JSON.stringify({ status: "saved" }),
    });
    reportHookResults(res.hook_results);
    showBanner(
      sp.kind === "lesson" ? `${sp.code} 已保存进入「教训」` : `${sp.code} 已保存进入「创建」`,
      "info"
    );
    await selectSpec(sp.slug);
    await loadSpecs();
  } catch (err) {
    showBanner(err.message, "error");
  }
}

async function executeArchiveSpec(sp, { excludeFromSearch = false } = {}) {
  try {
    const res = await api(`/api/specs/${encodeURIComponent(sp.slug)}/archive`, {
      method: "POST",
      body: JSON.stringify({ exclude_from_search: excludeFromSearch }),
    });
    reportHookResults(res.hook_results);
    const sidsToClose = new Set(getSpecSessions(sp).map((s) => s.session_id).filter(Boolean));
    if (state.activeSessionId) sidsToClose.add(state.activeSessionId);
    for (const sid of sidsToClose) {
      await api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" }).catch(() => {});
      disposeTerminal(sid);
    }
    delete state.activeTabBySpec[sp.slug];
    showBanner(
      excludeFromSearch ? `${sp.code} 已强制归档（不纳入检索）` : `${sp.code} 已归档`,
      "info"
    );
    await selectSpec(sp.slug);
    await loadSpecs();
  } catch (err) {
    showBanner(err.message, "error");
  }
}

async function executeDiscardLesson(sp) {
  try {
    const sidsToClose = new Set(getSpecSessions(sp).map((s) => s.session_id).filter(Boolean));
    if (state.activeSessionId) sidsToClose.add(state.activeSessionId);
    for (const sid of sidsToClose) {
      await api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" }).catch(() => {});
      disposeTerminal(sid);
    }
    delete state.activeTabBySpec[sp.slug];
    await api(`/api/specs/${encodeURIComponent(sp.slug)}`, { method: "DELETE" });
    state.selectedSlug = null;
    state.selectedSpec = null;
    showBanner(`${sp.code} 已丢弃并删除`, "info");
    await loadSpecs();
    if (state.specs.length > 0) {
      await selectSpec(state.specs[0].slug);
    } else {
      renderWorkspace();
    }
  } catch (err) {
    showBanner(err.message, "error");
  }
}

async function forceArchiveSelectedSpec() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  const isLesson = sp.kind === "lesson";
  openGateModal({
    title: isLesson ? "确认丢弃教训" : "确认强制归档",
    subtitle: isLesson
      ? `确定丢弃 ${sp.code}「${sp.title}」？将直接物理删除文件与记录，且不再重复提炼源会话。`
      : `确定强制归档 ${sp.code}「${sp.title}」？归档后不会纳入检索与语义召回。`,
    issues: [],
    forceLabel: isLesson ? "确认丢弃" : "强制归档",
    onForce: () =>
      isLesson
        ? executeDiscardLesson(sp)
        : executeArchiveSpec(sp, { excludeFromSearch: true }),
  });
}

function archiveLabel(sp) {
  return { reviewing: "审查中", publishing: "发布中", paused: "等待处理" }[sp.archive_job?.state];
}

async function startPublication(sp, target, policy) {
  try {
    const job = await api(`/api/specs/${encodeURIComponent(sp.slug)}/publication`, {
      method: "POST", body: JSON.stringify({target, policy}),
    });
    if (job.session_id) state.activeTabBySpec[sp.slug] = job.session_id;
    if (state.selectedSlug === sp.slug) await selectSpec(sp.slug);
    await loadSpecs();
  } catch (err) {
    showBanner(err.message, "error");
    await loadSpecs({syncSelected:true});
  }
}

async function archiveSelectedSpecWithGate() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  const issues = checkArchiveGate(sp);
  if (issues.length > 0) {
    openGateModal({
      title: "归档门禁未通过",
      subtitle: `${sp.code}「${sp.title}」存在未满足项，确认是否强制归档？`,
      issues,
      forceLabel: "强制归档",
      onForce: () => executeArchiveSpec(sp),
    });
    return;
  }
  let preview;
  try {
    preview = await api(`/api/specs/${encodeURIComponent(sp.slug)}/publication`);
  } catch (err) {
    openGateModal({
      title: "仅归档", subtitle: err.message, forceLabel: "仅归档",
      onForce: () => executeArchiveSpec(sp),
    });
    return;
  }
  if (state.selectedSlug !== sp.slug) return;
  const {target} = preview;
  const policy = document.getElementById("archive-policy");
  openGateModal({
    title: sp.archive_job ? "继续归档" : "归档 " + sp.code,
    subtitle: target.remote + " · " + target.branch,
    issues: sp.archive_job?.error ? [sp.archive_job.error] : [],
    forceLabel: sp.archive_job ? "继续并归档" : "发布并归档",
    forceVariant: "primary",
    onForce: () => startPublication(sp, target, policy.value),
  });
  document.querySelector("#gate-modal .modal-body").classList.remove("hidden");
  policy.value = sp.archive_job?.policy || preview.policy;
  policy.disabled = !!sp.archive_job;
  policy.classList.remove("hidden");
  const only = document.getElementById("btn-archive-only");
  only.classList.remove("hidden");
  only.onclick = () => { closeGateModal(); executeArchiveSpec(sp); };
}

async function handleStageAction() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  const action = document.getElementById("btn-stage-action").dataset.action;

  if (action === "save") {
    if (sp.kind === "lesson") {
      await executeSaveSpec(sp);
      return;
    }
    const issues = checkSaveGate(sp);
    if (issues.length > 0) {
      openGateModal({
        title: "保存门禁未通过",
        subtitle: `${sp.code}「${sp.title}」存在未完善项，确认是否强制保存？`,
        issues,
        forceLabel: "强制保存",
        onForce: () => executeSaveSpec(sp),
      });
      return;
    }
    await executeSaveSpec(sp);
  } else if (action === "implement") {
    await startAgentSession({ markInProgress: true });
  } else if (action === "archive") {
    await archiveSelectedSpecWithGate();
  }
}

async function dispatchPhaseToAgent(phaseId) {
  if (!state.selectedSpec) return;
  try {
    const dims = estimateTerminalDims();
    const res = await api(
      `/api/specs/${encodeURIComponent(state.selectedSpec.slug)}/dispatch-phase`,
      { method: "POST", body: JSON.stringify({ phase: phaseId, ...dims }) }
    );
    upsertSpecSession(state.selectedSpec, res.session);
    state.activeTabBySpec[state.selectedSpec.slug] = "main";
    if (res.session.claude_session_id) {
      state.selectedSpec.claude_session_id = res.session.claude_session_id;
    }
    if (res.status) state.selectedSpec.status = res.status;
    renderWorkspaceMetadataAndDoc(state.selectedSpec, { preserveScroll: true });
    renderTerminalTabs();
    applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
    attachTerminal(res.session.session_id);
    showBanner(`已派发 ${phaseId} 给当前 Agent 执行`, "info");
    await loadSpecs({ syncSelected: true });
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

// ── Terminal (per-session xterm.js pool + keep-alive WebSockets) ──────────

function ensureTerminalResizeObserver() {
  if (state.termResizeObserver) return;
  const container = document.getElementById("xterm-container");
  if (!container) return;
  window.addEventListener("resize", scheduleFitTerminal);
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

function estimateTerminalDims() {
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
    drawBoldTextInBrightColors: false,
    theme: {
      // Exact Windows Terminal / Win11 cmd Campbell 16-color palette
      background: "#0c0c0c",
      foreground: "#cccccc",
      cursor: "#ffffff",
      cursorAccent: "#0c0c0c",
      selectionBackground: "rgba(255, 255, 255, 0.25)",
      black: "#0c0c0c",
      red: "#c50f1f",
      green: "#13a10e",
      yellow: "#c19c00",
      blue: "#0037da",
      magenta: "#881798",
      cyan: "#3a96dd",
      white: "#cccccc",
      brightBlack: "#767676",
      brightRed: "#e74856",
      brightGreen: "#16c60c",
      brightYellow: "#f9f1a5",
      brightBlue: "#3b78ff",
      brightMagenta: "#b4009e",
      brightCyan: "#61d6d6",
      brightWhite: "#f2f2f2",
    },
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

  function clearTimers() {
    if (entry.reconnectTimer) {
      clearTimeout(entry.reconnectTimer);
      entry.reconnectTimer = null;
    }
    if (entry.heartbeatTimer) {
      clearInterval(entry.heartbeatTimer);
      entry.heartbeatTimer = null;
    }
    entry.awaitingPong = false;
  }

  function flushPendingInput() {
    if (!entry.ws || entry.ws.readyState !== WebSocket.OPEN) return;
    while (entry.pendingInput.length > 0) {
      const chunk = entry.pendingInput.shift();
      try {
        entry.ws.send(JSON.stringify({ type: "input", data: chunk }));
      } catch {
        entry.pendingInput.unshift(chunk);
        break;
      }
    }
  }

  function scheduleReconnect(immediate = false) {
    if (entry.disposed || entry.exited) return;
    if (entry.reconnectTimer) {
      if (!immediate) return;
      clearTimeout(entry.reconnectTimer);
      entry.reconnectTimer = null;
    }
    const delay = immediate
      ? 0
      : Math.min(8000, 400 * Math.pow(1.6, Math.min(entry.reconnectAttempts, 6)));
    entry.reconnectAttempts += 1;
    entry.reconnectTimer = setTimeout(() => {
      entry.reconnectTimer = null;
      connectWs();
    }, delay);
  }

  function ensureConnected() {
    if (entry.disposed || entry.exited) return;
    const rs = entry.ws ? entry.ws.readyState : WebSocket.CLOSED;
    if (rs === WebSocket.OPEN) {
      // Probe liveness immediately after wake/focus so half-open sockets recover fast
      if (!entry.awaitingPong) {
        try {
          entry.awaitingPong = true;
          entry.ws.send(JSON.stringify({ type: "ping" }));
        } catch {
          try {
            entry.ws.close();
          } catch {}
          scheduleReconnect(true);
        }
      }
      return;
    }
    if (rs === WebSocket.CONNECTING) return;
    scheduleReconnect(true);
  }

  entry.ensureConnected = ensureConnected;
  entry.clearTimers = clearTimers;

  term.onData((data) => {
    resetHorizontalScroll(slot);
    if (entry.disposed || entry.exited) return;
    if (entry.ws && entry.ws.readyState === WebSocket.OPEN) {
      try {
        entry.ws.send(JSON.stringify({ type: "input", data }));
        return;
      } catch {
        // Fall through to queue + reconnect
      }
    }
    // Queue keystrokes briefly while WebSocket auto-reconnects instead of silently dropping them
    entry.pendingInput.push(data);
    if (entry.pendingInput.length > 256) {
      entry.pendingInput.splice(0, entry.pendingInput.length - 256);
    }
    scheduleReconnect(true);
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

  function connectWs() {
    if (entry.disposed || entry.exited) return;
    if (entry.ws && (entry.ws.readyState === WebSocket.OPEN || entry.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const sinceParam = entry.lastSeq > 0 ? `?since=${entry.lastSeq}` : "";
    const ws = new WebSocket(`${proto}//${location.host}/ws/terminal/${sessionId}${sinceParam}`);
    entry.ws = ws;

    ws.onopen = () => {
      if (entry.ws !== ws) return;
      entry.reconnectAttempts = 0;
      entry.awaitingPong = false;
      // Force resize sync on reconnect so PTY dimensions always match xterm
      entry.lastSentCols = 0;
      entry.lastSentRows = 0;
      if (state.activeSessionId === sessionId) {
        fitTerminal();
        term.focus();
      }
      flushPendingInput();
      if (entry.heartbeatTimer) clearInterval(entry.heartbeatTimer);
      entry.heartbeatTimer = setInterval(() => {
        if (entry.disposed || entry.exited || entry.ws !== ws) return;
        if (ws.readyState !== WebSocket.OPEN) return;
        if (entry.awaitingPong) {
          // Missed prior pong: force close so onclose triggers clean reconnect
          try {
            ws.close();
          } catch {}
          return;
        }
        try {
          entry.awaitingPong = true;
          ws.send(JSON.stringify({ type: "ping" }));
        } catch {
          try {
            ws.close();
          } catch {}
        }
      }, 25000);
    };

    ws.onmessage = (evt) => {
      if (entry.ws !== ws) return;
      try {
        const msg = JSON.parse(evt.data);
        if (msg.type === "pong") {
          entry.awaitingPong = false;
          return;
        }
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
            state.reviewerProfile.session &&
            state.reviewerProfile.session.session_id === sessionId
          ) {
            state.reviewerProfile.session.status = msg.status;
            state.reviewerProfile.session.active_tool = msg.active_tool || null;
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
            scheduleIdleSync();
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
            scheduleIdleSync();
          }
        } else if (msg.type === "exit") {
          entry.exited = true;
          clearTimers();
          term.write("\r\n\x1b[90m[会话已退出]\x1b[0m\r\n");
          if (
            state.reviewerProfile.session &&
            state.reviewerProfile.session.session_id === sessionId
          ) {
            state.reviewerProfile.session.status = "exited";
            state.reviewerProfile.session.active_tool = null;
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
          syncAllData();
        }
      } catch {
        term.write(evt.data);
      }
    };

    ws.onerror = () => {
      if (entry.ws !== ws) return;
      try {
        ws.close();
      } catch {}
    };

    ws.onclose = (evt) => {
      if (entry.ws !== ws) return;
      if (entry.heartbeatTimer) {
        clearInterval(entry.heartbeatTimer);
        entry.heartbeatTimer = null;
      }
      entry.awaitingPong = false;
      if (entry.disposed || entry.exited) return;
      // 4404 means the backend session no longer exists (e.g. server restarted or session killed)
      if (evt && evt.code === 4404) {
        entry.exited = true;
        term.write("\r\n\x1b[90m[会话已结束或已失效]\x1b[0m\r\n");
        syncAllData();
        return;
      }
      scheduleReconnect(false);
    };
  }

  connectWs();
  state.termPool[sessionId] = entry;
  return entry;
}

let fitTimer = null;
function scheduleFitTerminal() {
  if (fitTimer) clearTimeout(fitTimer);
  fitTimer = setTimeout(() => {
    fitTimer = null;
    fitTerminal();
  }, 80);
}

function fitTerminal() {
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
      entry.term.resize(cols, rows);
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

function disposeTerminal(sessionId) {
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

function detachTerminal() {
  for (const entry of Object.values(state.termPool)) {
    entry.slot.classList.remove("slot-active");
  }
  state.activeSessionId = null;
}

function attachTerminal(sessionId) {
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
  requestAnimationFrame(() => {
    if (state.activeSessionId !== sessionId) return;
    fitTerminal();
    try {
      entry.term.refresh(0, Math.max(0, entry.term.rows - 1));
      entry.term.focus();
    } catch {}
  });
}

function reconnectActiveTerminals() {
  for (const entry of Object.values(state.termPool)) {
    if (!entry.disposed && !entry.exited && entry.ensureConnected) {
      entry.ensureConnected();
    }
  }
}

function formatSessionHint(session, specStatus) {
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

function renderTerminalTabs() {
  const tabsEl = document.getElementById("terminal-tabs");
  const chatBtn = document.getElementById("btn-open-chat");
  const verifyBtn = document.getElementById("btn-open-verify");
  const startBtn = document.getElementById("btn-start-session");
  const freshBtn = document.getElementById("btn-fresh-session");
  freshBtn.classList.add("hidden");
  const stopBtn = document.getElementById("btn-stop-session");
  if (!tabsEl) return;

  tabsEl.innerHTML = "";
  const sp = state.selectedSpec;
  const specStatus = sp ? sp.status : "";
  const isArchived = specStatus === "archived" || specStatus === "done";

  if (!sp || isArchived) {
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

  if (chatBtn) chatBtn.classList.remove("hidden");
  verifyBtn.classList.remove("hidden");

  const activeTab = getActiveTabForSpec(sp);
  state.activeTabBySpec[sp.slug] = activeTab;
  const mainSess = getSpecMainSession(sp);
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
    <span class="term-tab-label">开发</span>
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
    const tabLabel = isChat ? vTitle : `验证: ${vTitle}`;
    const vHint = formatSessionHint(vs, specStatus);
    const tab = document.createElement("div");
    tab.role = "tab";
    tab.tabIndex = 0;
    tab.className = "term-tab" + (isActive ? " active" : "");
    tab.dataset.tabId = vs.session_id;
    tab.dataset.tabKind = isChat ? "chat" : "verify";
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
    closeBtn.title = isChat ? "关闭并结束此会话" : "关闭并结束此验证会话";
    closeBtn.setAttribute("aria-label", `关闭 ${tabLabel}`);
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      closeSideTab(vs.session_id);
    });
    tab.appendChild(closeBtn);
    tab.addEventListener("click", () => switchTerminalTab(vs.session_id));
    tab.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        switchTerminalTab(vs.session_id);
      }
    });
    tabsEl.appendChild(tab);
  }

  // Right-side main-session lifecycle buttons (only relevant on "开发" tab)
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

function switchTerminalTab(tabId) {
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
  const sp = state.selectedSpec;
  try {
    await api(`/api/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
  } catch (err) {
    if (err.status !== 404) {
      showBanner(`关闭会话失败: ${err.message}`, "error");
      return;
    }
  }
  disposeTerminal(sessionId);
  if (sp) {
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
  await loadSpecs();
}

async function launchChatSession() {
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
    if (sess) {
      upsertSpecSession(sp, sess);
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

// ── Launch Verify Modal ──────────────────────────────────────────────────

async function openVerifyModal() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  if (sp.kind === "lesson" || sp.status === "archived" || sp.status === "done") return;

  state.verifyModal.repos = [];
  state.verifyModal.selectedProjects = new Set();
  state.verifyModal.selectedCases = new Set();
  document.getElementById("verify-note").value = "";
  document.getElementById("verify-modal").classList.remove("hidden");
  await loadVerifyWorkspaceContext();
}

function closeVerifyModal() {
  document.getElementById("verify-modal").classList.add("hidden");
}

async function loadVerifyWorkspaceContext() {
  const sp = state.selectedSpec;
  if (!sp) return;
  const projContainer = document.getElementById("verify-projects-list");
  const casesEl = document.getElementById("verify-cases-list");
  const seq = ++state.verifyModal.requestSeq;

  projContainer.innerHTML = '<div class="muted">正在递归扫描本项目及子项目的 Git Diff...</div>';
  casesEl.innerHTML = '<div class="muted">正在加载常驻 verify/*.md...</div>';
  updateVerifyLaunchButton();

  try {
    const ctx = await api(`/api/specs/${encodeURIComponent(sp.slug)}/verify-context`);
    if (seq !== state.verifyModal.requestSeq) return;

    const repos = (ctx && Array.isArray(ctx.repos) ? ctx.repos : []);
    state.verifyModal.repos = repos;

    // Auto-check repos with actual git uncommitted changes; if all clean, default to root project
    const dirtyRepos = repos.filter((r) => r.dirty);
    if (dirtyRepos.length > 0) {
      state.verifyModal.selectedProjects = new Set(dirtyRepos.map((r) => r.name));
    } else if (repos.length > 0) {
      state.verifyModal.selectedProjects = new Set([repos[0].name]);
    } else {
      state.verifyModal.selectedProjects = new Set([sp.project]);
    }

    const validKeys = new Set();
    for (const r of repos) {
      if (state.verifyModal.selectedProjects.has(r.name)) {
        for (const v of r.verifies || []) {
          validKeys.add(`${r.name}:${v.name}`);
        }
      }
    }
    for (const k of Array.from(state.verifyModal.selectedCases)) {
      if (!validKeys.has(k)) state.verifyModal.selectedCases.delete(k);
    }

    renderVerifyProjectsList();
    renderVerifyCasesList();
  } catch (err) {
    if (seq !== state.verifyModal.requestSeq) return;
    projContainer.innerHTML = `<div class="muted">检测失败：${escapeHtml(err.message)}</div>`;
    casesEl.innerHTML = "";
    updateVerifyLaunchButton();
  }
}

function renderVerifyProjectsList() {
  const container = document.getElementById("verify-projects-list");
  container.innerHTML = "";

  const repos = state.verifyModal.repos;
  if (repos.length === 0) {
    container.innerHTML = '<div class="muted">未发现工作区目录</div>';
    return;
  }

  for (const r of repos) {
    const checked = state.verifyModal.selectedProjects.has(r.name);
    const chip = document.createElement("label");
    chip.className = "verify-proj-chip" + (checked ? " checked" : "");
    chip.dataset.project = r.name;
    chip.dataset.dirty = r.dirty ? "1" : "0";
    const sampleTip =
      r.sample_files && r.sample_files.length > 0
        ? "\n改动文件:\n- " + r.sample_files.join("\n- ")
        : "";
    chip.title = `${r.is_root ? "当前项目" : "子项目 (" + r.rel_path + ")"}\n${r.root_path}${sampleTip}`;

    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = checked;
    cb.value = r.name;
    cb.addEventListener("change", () => {
      if (cb.checked) state.verifyModal.selectedProjects.add(r.name);
      else state.verifyModal.selectedProjects.delete(r.name);
      chip.classList.toggle("checked", cb.checked);
      const allowedRepos = state.verifyModal.selectedProjects;
      for (const k of Array.from(state.verifyModal.selectedCases)) {
        const projName = k.slice(0, k.indexOf(":"));
        if (!allowedRepos.has(projName)) state.verifyModal.selectedCases.delete(k);
      }
      renderVerifyCasesList();
    });

    const span = document.createElement("span");
    span.textContent = r.name;
    chip.appendChild(cb);
    chip.appendChild(span);

    if (r.dirty) {
      const badge = document.createElement("span");
      badge.className = "verify-diff-badge dirty";
      badge.textContent = `已改 ${r.changed_files}`;
      chip.appendChild(badge);
    }

    container.appendChild(chip);
  }
}

function updateVerifyLaunchButton() {
  const count = state.verifyModal.selectedCases.size;
  const btn = document.getElementById("btn-launch-verify");
  btn.disabled = count === 0;
  btn.textContent = count > 1 ? `启动验证 (${count})` : "启动验证";
}

function renderVerifyCasesList() {
  const listEl = document.getElementById("verify-cases-list");
  listEl.innerHTML = "";
  const selectedRepos = state.verifyModal.repos.filter((r) =>
    state.verifyModal.selectedProjects.has(r.name)
  );

  if (selectedRepos.length === 0) {
    listEl.innerHTML = '<div class="muted">请先勾选项目</div>';
    updateVerifyLaunchButton();
    return;
  }

  const totalCases = selectedRepos.reduce(
    (sum, r) => sum + ((r.verifies && r.verifies.length) || 0),
    0
  );

  if (totalCases === 0) {
    listEl.innerHTML = '<div class="muted">暂无 verify/*.md</div>';
    updateVerifyLaunchButton();
    return;
  }

  const showGroupHeaders = selectedRepos.length > 1;
  for (const grp of selectedRepos) {
    if (!grp.verifies || grp.verifies.length === 0) continue;

    const block = document.createElement("div");
    block.className = "verify-group";

    if (showGroupHeaders) {
      const header = document.createElement("div");
      header.className = "verify-group-header";
      header.textContent = grp.name;
      block.appendChild(header);
    }

    for (const v of grp.verifies) {
      const key = `${grp.name}:${v.name}`;
      const row = document.createElement("label");
      row.className = "verify-case-item";
      row.dataset.verifyKey = key;
      row.title = `verify/${v.name}.md`;

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "verify-case-cb";
      cb.value = key;
      cb.checked = state.verifyModal.selectedCases.has(key);
      cb.addEventListener("change", () => {
        if (cb.checked) state.verifyModal.selectedCases.add(key);
        else state.verifyModal.selectedCases.delete(key);
        updateVerifyLaunchButton();
      });

      const titleEl = document.createElement("span");
      titleEl.className = "verify-case-title";
      titleEl.textContent = v.title;

      row.appendChild(cb);
      row.appendChild(titleEl);
      block.appendChild(row);
    }

    listEl.appendChild(block);
  }
  updateVerifyLaunchButton();
}

async function launchVerifySessions() {
  const sp = state.selectedSpec;
  if (!sp) return;
  const verifies = Array.from(state.verifyModal.selectedCases).map((key) => {
    const idx = key.indexOf(":");
    return { project: key.slice(0, idx), name: key.slice(idx + 1) };
  });
  if (verifies.length === 0) {
    showBanner("请至少选择一个验证项", "warn");
    return;
  }
  const changedProjects = Array.from(state.verifyModal.selectedProjects);
  const note = document.getElementById("verify-note").value.trim();
  const dims = estimateTerminalDims();
  const btn = document.getElementById("btn-launch-verify");
  btn.disabled = true;
  try {
    const res = await api(
      `/api/specs/${encodeURIComponent(sp.slug)}/verify-sessions`,
      {
        method: "POST",
        body: JSON.stringify({
          changed_projects: changedProjects.length ? changedProjects : [sp.project],
          verifies,
          note,
          ...dims,
        }),
      }
    );
    closeVerifyModal();
    const created = res.sessions || [];
    for (const s of created) {
      upsertSpecSession(sp, s);
    }
    if (created.length > 0) {
      applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
      switchTerminalTab(created[0].session_id);
      showBanner(`已启动 ${created.length} 个独立 Verify 验证会话`, "info");
    }
    await loadSpecs();
  } catch (err) {
    showBanner(`启动验证失败: ${err.message}`, "error");
    updateVerifyLaunchButton();
  }
}

// ── Reviewer Persona & Skill Iteration Workspace ────────────────────────────────

function renderReviewerAssetSelect() {
  const select = document.getElementById("reviewer-asset-select");
  if (!select) return;
  const assets = state.reviewerProfile.assets || [];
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
  if (state.reviewerProfile.selectedAssetId) {
    select.value = state.reviewerProfile.selectedAssetId;
  }
}

function renderReviewerDoc({ preserveScroll = false } = {}) {
  const assets = state.reviewerProfile.assets || [];
  const current = assets.find((a) => a.id === state.reviewerProfile.selectedAssetId) || assets[0] || null;
  if (current) {
    state.reviewerProfile.selectedAssetId = current.id;
  }
  renderReviewerAssetSelect();
  renderMarkdown(current ? current.content : "（未找到偏好或 Prompt 文档）", {
    preserveScroll,
    slug: current ? `reviewer:${current.id}` : "reviewer:empty",
    diff: current ? current.diff || "" : "",
  });
}

function renderReviewerTerminalTabs() {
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

  const sess = state.reviewerProfile.session;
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

async function refreshReviewerProfile({ preserveScroll = true } = {}) {
  const data = await api("/api/reviewer/profile");
  state.reviewerProfile.repoRoot = data.repo_root || "";
  state.reviewerProfile.assets = Array.isArray(data.assets) ? data.assets : [];
  if (data.session) {
    state.reviewerProfile.session = data.session;
  } else if (state.reviewerProfile.session && state.reviewerProfile.session.status !== "exited") {
    state.reviewerProfile.session = null;
  }
  if (state.workspaceMode === "reviewer") {
    renderReviewerDoc({ preserveScroll });
    renderReviewerTerminalTabs();
  }
}

async function ensureReviewerSession({ resume = true } = {}) {
  const dims = estimateTerminalDims();
  const res = await api("/api/reviewer/session", {
    method: "POST",
    body: JSON.stringify({ reuse_existing: true, resume, ...dims }),
  });
  if (res && res.session) {
    state.reviewerProfile.session = res.session;
    if (state.workspaceMode === "reviewer") {
      renderReviewerTerminalTabs();
      applyPaneVisibility({ showAgent: true, showDoc: true });
      attachTerminal(res.session.session_id);
    }
  }
}

async function openReviewerWorkspace() {
  state.workspaceMode = "reviewer";
  state.selectedSlug = null;
  state.selectedSpec = null;
  state.selectedPhaseId = null;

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
    document.getElementById("btn-open-dir").title = `Spec Hub 仓库：${state.reviewerProfile.repoRoot}`;
    applyPaneVisibility({ showAgent: true, showDoc: true });
    const sess = state.reviewerProfile.session;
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

// ── Create Spec Modal ────────────────────────────────────────────────────

// ── Intake Pool Tray-Style Bottom Popover Menu ──────────────────────────────

function isIntakePopoverOpen() {
  const pop = document.getElementById("intake-popover");
  return !!pop && !pop.classList.contains("hidden");
}

function updateIntakeIndicator() {
  const dot = document.getElementById("intake-pool-dot");
  if (!dot) return;
  const pendingCount = (state.intake.orders || []).filter(
    (o) => o.status === "queued" || o.status === "error"
  ).length;
  dot.classList.toggle("hidden", pendingCount === 0);
}

function renderIntakePopover() {
  const daemon = state.intake.daemon || { enabled: false };
  const dot = document.getElementById("intake-daemon-dot");
  const toggleBtn = document.getElementById("btn-intake-toggle-daemon");
  if (dot) {
    dot.className = "status-dot " + (daemon.enabled ? "dot-running" : "dot-none");
    dot.title = daemon.enabled ? "Daemon 运行中" : "Daemon 已停止";
  }
  if (toggleBtn) {
    toggleBtn.textContent = daemon.enabled ? "停止" : "启动";
    toggleBtn.classList.toggle("btn-primary", !daemon.enabled);
    toggleBtn.classList.toggle("btn-ghost", !!daemon.enabled);
  }

  const STATUS_LABELS = {
    queued: "待接单",
    claimed: "已接单",
    done: "已完成",
    error: "异常",
  };

  const orders = (state.intake.orders || []).filter((o) => o.status !== "dismissed");
  const listEl = document.getElementById("intake-order-list");
  if (!listEl) return;
  listEl.innerHTML = "";
  if (orders.length === 0) {
    listEl.innerHTML = '<div class="muted" style="padding:8px 6px;">暂无单据</div>';
    return;
  }

  for (const o of orders) {
    const row = document.createElement("div");
    const clickable = !!o.spec_slug;
    row.className = "intake-row" + (clickable ? " clickable" : "");
    row.dataset.orderId = String(o.id);
    row.dataset.status = o.status;
    if (o.spec_slug) row.dataset.specSlug = o.spec_slug;
    if (o.reason) row.title = o.reason;

    const main = document.createElement("div");
    main.className = "intake-row-main";
    const title = document.createElement("div");
    title.className = "intake-row-title";
    title.textContent = o.title || `(${o.external_id})`;
    const meta = document.createElement("div");
    meta.className = "intake-row-meta";
    meta.textContent = o.project_name || "未指定项目";
    main.appendChild(title);
    main.appendChild(meta);

    const right = document.createElement("div");
    right.className = "intake-row-right";
    const badge = document.createElement("span");
    badge.className = `intake-row-status ${o.status}`;
    badge.textContent = STATUS_LABELS[o.status] || o.status;
    right.appendChild(badge);

    if (o.status === "queued" || o.status === "error") {
      const dismissBtn = document.createElement("button");
      dismissBtn.type = "button";
      dismissBtn.className = "intake-dismiss-btn";
      dismissBtn.title = "忽略";
      dismissBtn.textContent = "×";
      dismissBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        try {
          await api(`/api/intake/orders/${o.id}/dismiss`, {
            method: "POST",
            body: JSON.stringify({}),
          });
          await loadIntakeOrders();
        } catch (err) {
          showBanner(`忽略失败: ${err.message}`, "error");
        }
      });
      right.appendChild(dismissBtn);
    }

    row.appendChild(main);
    row.appendChild(right);

    if (clickable) {
      row.addEventListener("click", async () => {
        closeIntakePopover();
        await loadSpecs();
        await selectSpec(o.spec_slug);
      });
    }
    listEl.appendChild(row);
  }
}

async function loadIntakeOrders() {
  try {
    const res = await api("/api/intake/orders");
    state.intake.orders = (res && Array.isArray(res.orders)) ? res.orders : [];
    state.intake.daemon = (res && res.daemon) ? res.daemon : { enabled: false };
    updateIntakeIndicator();
    if (isIntakePopoverOpen()) {
      renderIntakePopover();
    }
  } catch (_) {
    // Non-fatal during background poll
  }
}

async function toggleIntakePopover(e) {
  if (e) e.stopPropagation();
  if (isIntakePopoverOpen()) {
    closeIntakePopover();
    return;
  }
  const pop = document.getElementById("intake-popover");
  const btn = document.getElementById("btn-intake-pool");
  if (!pop) return;
  pop.classList.remove("hidden");
  if (btn) {
    btn.classList.add("active");
    btn.setAttribute("aria-expanded", "true");
  }
  await loadIntakeOrders();
  renderIntakePopover();
}

function closeIntakePopover() {
  const pop = document.getElementById("intake-popover");
  const btn = document.getElementById("btn-intake-pool");
  if (pop) pop.classList.add("hidden");
  if (btn) {
    btn.classList.remove("active");
    btn.setAttribute("aria-expanded", "false");
  }
}

async function toggleIntakeDaemon() {
  const cur = !!(state.intake.daemon && state.intake.daemon.enabled);
  const btn = document.getElementById("btn-intake-toggle-daemon");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/intake/daemon", {
      method: "POST",
      body: JSON.stringify({ enabled: !cur }),
    });
    if (res && res.daemon) state.intake.daemon = res.daemon;
    await loadIntakeOrders();
    renderIntakePopover();
  } catch (err) {
    showBanner(`切换 Daemon 失败: ${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function openCreateModal() {
  agentUI.createOptions();
  document.getElementById("create-modal").classList.remove("hidden");
  document.getElementById("create-idea").focus();
}

function closeCreateModal() {
  document.getElementById("create-modal").classList.add("hidden");
}

async function launchCreateSession() {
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
    // Select the newly materialized draft spec immediately (with its live Claude session in split view)
    state.selectedSlug = res.spec.slug;
    state.selectedSpec = await api(`/api/specs/${encodeURIComponent(res.spec.slug)}`);
    upsertSpecSession(state.selectedSpec, res.session);
    state.activeTabBySpec[res.spec.slug] = "main";
    await loadProjects();
    await loadSpecs();
    renderWorkspace();
  } catch (err) {
    showBanner(err.message, "error");
  }
}

// ── Ctrl+K Palette ───────────────────────────────────────────────────────

function openPalette() {
  const modal = document.getElementById("palette-modal");
  const input = document.getElementById("palette-input");
  modal.classList.remove("hidden");
  input.value = "";
  input.focus();
  queryPalette("");
}

function closePalette() {
  document.getElementById("palette-modal").classList.add("hidden");
}

async function queryPalette(q) {
  const url = q.trim()
    ? `/api/specs?kind=all&q=${encodeURIComponent(q.trim())}&limit=15`
    : `/api/specs?kind=all&limit=15`;
  state.paletteItems = await api(url);
  state.paletteIndex = 0;
  renderPalette();
}

function renderPalette() {
  const el = document.getElementById("palette-results");
  el.innerHTML = "";
  if (state.paletteItems.length === 0) {
    el.innerHTML = '<div class="muted" style="padding:14px">未找到匹配的 Spec</div>';
    return;
  }
  state.paletteItems.forEach((sp, idx) => {
    const row = document.createElement("div");
    row.className = "palette-item" + (idx === state.paletteIndex ? " selected" : "");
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

// ── Resizable Sidebar ────────────────────────────────────────────────────

function wireSidebarResizer() {
  const resizer = document.getElementById("sidebar-resizer");
  const sidebar = document.getElementById("sidebar");
  let dragging = false;

  resizer.addEventListener("mousedown", () => {
    dragging = true;
    resizer.classList.add("dragging");
    document.body.style.cursor = "col-resize";
  });

  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    sidebar.style.width = `${Math.max(268, Math.min(520, e.clientX))}px`;
  });

  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    resizer.classList.remove("dragging");
    document.body.style.cursor = "";
    fitTerminal();
  });
}

// ── Event Wiring ─────────────────────────────────────────────────────────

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

  resizer.addEventListener("mousedown", (e) => {
    e.preventDefault();
    dragging = true;
    resizer.classList.add("dragging");
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
  });

  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const rect = bodyEl.getBoundingClientRect();
    if (rect.width <= 0) return;
    lastRatio = applyRatio(((e.clientX - rect.left) / rect.width) * 100);
  });

  window.addEventListener("mouseup", () => {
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

  resizer.addEventListener("dblclick", () => {
    lastRatio = applyRatio(50);
    try {
      localStorage.setItem(STORAGE_KEY, "50");
    } catch {}
    fitTerminal();
  });
}

function wireEvents() {
  wireSidebarResizer();
  wirePaneResizer();

  document.getElementById("project-picker-trigger").addEventListener("click", (e) => {
    e.stopPropagation();
    toggleProjectPicker();
  });
  document.getElementById("project-filter-input").addEventListener("input", (e) => {
    renderProjectPickerList(e.target.value);
  });
  document.addEventListener("click", (e) => {
    const picker = document.getElementById("project-picker");
    if (!picker.contains(e.target)) closeProjectPicker();
  });

  let searchTimer = null;
  document.getElementById("search-input").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadSpecs, 140);
  });

  document.getElementById("btn-reviewer-profile").addEventListener("click", openReviewerWorkspace);
  document.getElementById("reviewer-asset-select").addEventListener("change", (e) => {
    state.reviewerProfile.selectedAssetId = e.target.value;
    renderReviewerDoc({ preserveScroll: false });
  });
  document.getElementById("btn-manage-plugins").addEventListener("click", openPluginsModal);
  document.getElementById("btn-close-plugins").addEventListener("click", closePluginsModal);
  document.getElementById("btn-install-plugin").addEventListener("click", handleInstallPlugin);
  document.querySelector("#plugins-modal .modal-backdrop").addEventListener("click", closePluginsModal);

  document.getElementById("btn-manage-projects").addEventListener("click", openProjectsModal);
  document.getElementById("btn-empty-projects").addEventListener("click", openProjectsModal);
  document.getElementById("btn-close-projects").addEventListener("click", closeProjectsModal);
  document.getElementById("btn-pick-project-dir").addEventListener("click", handlePickProjectDir);
  document.getElementById("new-proj-path").addEventListener("input", syncDerivedProjectName);
  document.getElementById("new-proj-name").addEventListener("input", (e) => {
    e.target.dataset.autoDerived = e.target.value.trim() ? "0" : "";
  });
  document.getElementById("btn-add-project").addEventListener("click", handleAddProject);
  document.querySelector("#projects-modal .modal-backdrop").addEventListener("click", closeProjectsModal);

  document.getElementById("btn-create-spec").addEventListener("click", openCreateModal);
  document.getElementById("btn-empty-create").addEventListener("click", openCreateModal);
  document.getElementById("btn-close-modal").addEventListener("click", closeCreateModal);
  document.getElementById("btn-cancel-create").addEventListener("click", closeCreateModal);
  document.getElementById("btn-launch-create").addEventListener("click", launchCreateSession);
  document.querySelector("#create-modal .modal-backdrop").addEventListener("click", closeCreateModal);
  document.getElementById("btn-open-chat").addEventListener("click", launchChatSession);
  document.getElementById("btn-open-verify").addEventListener("click", openVerifyModal);
  document.getElementById("btn-refresh-verify-diff").addEventListener("click", loadVerifyWorkspaceContext);
  document.getElementById("btn-close-verify").addEventListener("click", closeVerifyModal);
  document.getElementById("btn-cancel-verify").addEventListener("click", closeVerifyModal);
  document.getElementById("btn-launch-verify").addEventListener("click", launchVerifySessions);
  document.querySelector("#verify-modal .modal-backdrop").addEventListener("click", closeVerifyModal);
  document.querySelector("#palette-modal .modal-backdrop").addEventListener("click", closePalette);

  let palTimer = null;
  document.getElementById("palette-input").addEventListener("input", (e) => {
    clearTimeout(palTimer);
    palTimer = setTimeout(() => queryPalette(e.target.value), 120);
  });

  document.getElementById("palette-input").addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      state.paletteIndex = Math.min(state.paletteItems.length - 1, state.paletteIndex + 1);
      renderPalette();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      state.paletteIndex = Math.max(0, state.paletteIndex - 1);
      renderPalette();
    } else if (e.key === "Enter" && state.paletteItems[state.paletteIndex]) {
      e.preventDefault();
      const target = state.paletteItems[state.paletteIndex];
      closePalette();
      selectSpec(target.slug);
    }
  });

  window.addEventListener("keydown", (e) => {
    if (document.getElementById("agent-settings").open) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      openPalette();
    } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "n") {
      e.preventDefault();
      openCreateModal();
    } else if (e.key === "Escape") {
      closeProjectPicker();
      closePluginsModal();
      closeProjectsModal();
      closeIntakePopover();
      closePalette();
      closeCreateModal();
      closeVerifyModal();
      closeGateModal();
    } else if ((e.key === "ArrowUp" || e.key === "ArrowDown") && !e.ctrlKey && !e.metaKey && !e.altKey) {
      // Allow Up/Down arrow navigation across visible sidebar spec cards unless
      // focus is inside an input/textarea/select, xterm terminal, or an open modal/picker.
      const active = document.activeElement;
      const inInput =
        active &&
        (active.tagName === "INPUT" ||
          active.tagName === "TEXTAREA" ||
          active.tagName === "SELECT" ||
          active.isContentEditable ||
          (active.closest && active.closest(".xterm")));
      const modalOpen = !!document.querySelector(".modal:not(.hidden)");
      const pickerOpen = !document.getElementById("project-picker-menu").classList.contains("hidden");
      if (inInput || modalOpen || pickerOpen) return;

      const cards = Array.from(document.querySelectorAll("#spec-groups .spec-card"));
      if (cards.length === 0) return;
      e.preventDefault();
      const idx = cards.findIndex((c) => c.dataset.slug === state.selectedSlug);
      const delta = e.key === "ArrowDown" ? 1 : -1;
      const nextIdx =
        idx < 0
          ? delta > 0
            ? 0
            : cards.length - 1
          : Math.max(0, Math.min(cards.length - 1, idx + delta));
      if (nextIdx === idx) return;
      const targetSlug = cards[nextIdx].dataset.slug;
      if (!targetSlug) return;
      selectSpec(targetSlug).then(() => {
        const el = document.querySelector(
          `#spec-groups .spec-card[data-slug="${CSS.escape(targetSlug)}"]`
        );
        if (el) el.scrollIntoView({ block: "nearest" });
      });
    }
  });

  document.getElementById("btn-open-dir").addEventListener("click", openCurrentProjectDir);
  document.getElementById("btn-stage-action").addEventListener("click", handleStageAction);
  document.getElementById("btn-quick-archive").addEventListener("click", forceArchiveSelectedSpec);
  document.getElementById("btn-close-gate").addEventListener("click", closeGateModal);
  document.getElementById("btn-cancel-gate").addEventListener("click", closeGateModal);
  document.getElementById("btn-force-gate").addEventListener("click", confirmForceGate);
  document.querySelector("#gate-modal .modal-backdrop").addEventListener("click", closeGateModal);
  document.getElementById("btn-toggle-agent").addEventListener("click", toggleAgentPane);
  document.getElementById("btn-toggle-doc").addEventListener("click", toggleDocPane);

  document.getElementById("btn-fresh-session").addEventListener("click", () => {
    if (state.workspaceMode === "reviewer") {
      ensureReviewerSession({resume:false}).catch(err => showBanner(err.message, "error"));
    } else {
      startAgentSession({markInProgress:false, preserveLayout:true, fresh:true});
    }
  });

  document.getElementById("btn-start-session").addEventListener("click", () => {
    if (state.workspaceMode === "reviewer") {
      ensureReviewerSession().catch((err) => showBanner(err.message, "error"));
      return;
    }
    startAgentSession({ markInProgress: false, preserveLayout: true });
  });

  document.getElementById("btn-stop-session").addEventListener("click", async () => {
    if (state.workspaceMode === "reviewer") {
      const rSess = state.reviewerProfile.session;
      const rSid = (rSess && rSess.session_id) || state.activeSessionId;
      if (!rSid) return;
      try {
        await api(`/api/sessions/${encodeURIComponent(rSid)}`, { method: "DELETE" });
        disposeTerminal(rSid);
        state.reviewerProfile.session = null;
        renderReviewerTerminalTabs();
        applyPaneVisibility({ showAgent: true, showDoc: true });
      } catch (err) {
        showBanner(err.message, "error");
      }
      return;
    }
    const sp = state.selectedSpec;
    const mainSess = getSpecMainSession(sp);
    const sid = (mainSess && mainSess.session_id) || state.activeSessionId;
    if (!sid) return;
    try {
      await api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" });
      disposeTerminal(sid);
      if (sp) {
        if (mainSess?.thread_id) sp.codex_thread_id = mainSess.thread_id;
        sp.session = null;
        if (Array.isArray(sp.sessions)) {
          sp.sessions = sp.sessions.filter((s) => s.session_id !== sid);
        }
        renderTerminalTabs();
        const remainingSide = getSpecSideSessions(sp).find((v) => v.status !== "exited");
        if (remainingSide) {
          switchTerminalTab(remainingSide.session_id);
        } else {
          applyPaneVisibility({ showAgent: true, showDoc: true });
        }
      }
      await loadSpecs();
    } catch (err) {
      showBanner(err.message, "error");
    }
  });

  document.getElementById("btn-doc-rendered").addEventListener("click", () => {
    state.docMode = "rendered";
    applyDocMode();
  });

  document.getElementById("btn-doc-raw").addEventListener("click", () => {
    state.docMode = "raw";
    applyDocMode();
  });

  const docDiffBtn = document.getElementById("btn-doc-diff");
  if (docDiffBtn) {
    docDiffBtn.addEventListener("click", () => {
      state.docMode = "diff";
      applyDocMode();
    });
  }

  const intakePoolBtn = document.getElementById("btn-intake-pool");
  if (intakePoolBtn) intakePoolBtn.addEventListener("click", toggleIntakePopover);
  const toggleDaemonBtn = document.getElementById("btn-intake-toggle-daemon");
  if (toggleDaemonBtn) toggleDaemonBtn.addEventListener("click", toggleIntakeDaemon);
  document.addEventListener("click", (e) => {
    if (!isIntakePopoverOpen()) return;
    const wrap = document.getElementById("intake-popover-wrap");
    if (wrap && !wrap.contains(e.target)) {
      closeIntakePopover();
    }
  });
}

async function loadAppMeta() {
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

async function boot() {
  wireEvents();
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      reconnectActiveTerminals();
      scheduleFitTerminal();
    }
  });
  window.addEventListener("beforeunload", (e) => {
    // In browser mode (`spechub ui`), warn before closing when in-progress specs or distilling lessons exist.
    // Desktop mode (`pywebview`) uses native `window.events.closing` dialog instead.
    if (window.pywebview) return;
    const hasActive = (state.specs || []).some(
      (s) =>
        (s.kind !== "lesson" && s.status === "in_progress") ||
        (s.kind === "lesson" && (s.status === "draft" || s.status === "in_progress"))
    );
    if (hasActive) {
      e.preventDefault();
      e.returnValue = "";
    }
  });
  window.addEventListener("focus", () => {
    reconnectActiveTerminals();
  });
  window.addEventListener("online", () => {
    reconnectActiveTerminals();
  });
  await loadAppMeta();
  await loadProjects();
  await loadSpecs();
  await loadIntakeOrders();
  setInterval(async () => {
    if (document.hidden) return;
    await syncAllData({ refreshProjects: true });
    await loadIntakeOrders();
  }, 5000);
}

boot();
