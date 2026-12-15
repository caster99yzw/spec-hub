/* Spec Hub Desktop Workbench — SPEC-NNN cards, project manager, auto-resume in-progress Claude sessions */

const STATUS_GROUPS = [
  { key: "draft", label: "草稿" },
  { key: "saved", label: "创建" },
  { key: "in_progress", label: "开发中" },
  { key: "archived", label: "归档" },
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
  collapsedGroups: { archived: true },
  termPool: {},
  termResizeObserver: null,
  activeSessionId: null,
  paletteItems: [],
  paletteIndex: 0,
};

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
    setTimeout(fitTerminal, 30);
  }
}

async function toggleAgentPane() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  if (sp.status === "archived" || sp.status === "done") return;

  if (state.showAgent) {
    // Closing Agent falls back to Doc-only
    applyPaneVisibility({ showAgent: false, showDoc: true });
    return;
  }

  // Opening Agent: keep current Doc visibility (split if Doc is open, terminal-only otherwise)
  applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
  const hasLiveSession = !!(sp.session && sp.session.status !== "exited");
  if (!hasLiveSession) {
    await startClaudeSession({ markInProgress: false, preserveLayout: true });
  } else {
    attachTerminal(sp.session.session_id);
  }
}

function toggleDocPane() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  const isArchived = sp.status === "archived" || sp.status === "done";
  if (isArchived) return;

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
    delBtn.addEventListener("click", async () => {
      if (!confirm(`确定卸载插件「${p.name}」？`)) return;
      try {
        await api(`/api/plugins/${encodeURIComponent(p.name)}`, { method: "DELETE" });
        await loadAndRenderPlugins();
      } catch (err) {
        showBanner(err.message, "error");
      }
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
    renameBtn.addEventListener("click", async () => {
      const nextName = prompt(`修改项目名称（原名：${p.name}）：`, p.name);
      if (nextName === null) return;
      const trimmed = nextName.trim();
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
    });

    const delBtn = document.createElement("button");
    delBtn.className = "btn btn-danger btn-sm";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", async () => {
      if (!confirm(`确定从 Spec Hub 中移除项目「${p.name}」及其 ${p.spec_count} 条索引记录？（不会删除磁盘源码和文档）`)) {
        return;
      }
      try {
        const projectSessionIds = new Set(
          state.specs
            .filter((s) => s.project === p.name && s.session && s.session.session_id)
            .map((s) => s.session.session_id)
        );
        if (
          state.selectedSpec &&
          state.selectedSpec.project === p.name &&
          state.selectedSpec.session &&
          state.selectedSpec.session.session_id
        ) {
          projectSessionIds.add(state.selectedSpec.session.session_id);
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
  if (state.selectedProject) params.set("project", state.selectedProject);
  if (q) params.set("q", q);
  state.specs = await api(`/api/specs?${params.toString()}`);

  const activeCount = state.specs.filter(
    (s) => s.session && s.session.status !== "exited"
  ).length;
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
    await loadSpecs({ syncSelected: true });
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
    // Merge any legacy 'done' specs into 'archived' visually if present
    const items = state.specs.filter((s) =>
      grp.key === "archived"
        ? s.status === "archived" || s.status === "done"
        : s.status === grp.key
    );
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

        const sessStatus = sp.session ? sp.session.status : "none";
        const row1 = document.createElement("div");
        row1.className = "spec-card-row1";
        row1.innerHTML = `
          <span class="spec-code">${escapeHtml(sp.code)}</span>
          <span class="spec-card-title">${escapeHtml(sp.title)}</span>
          <span class="status-dot dot-${sessStatus}" title="Claude 会话: ${sessStatus}"></span>
        `;
        card.appendChild(row1);

        const dateText = (sp.doc_date || sp.created_at || "").slice(0, 10);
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

async function selectSpec(slug) {
  state.selectedSlug = slug;
  state.selectedPhaseId = null;
  const sp = await api(`/api/specs/${encodeURIComponent(slug)}`);
  state.selectedSpec = sp;
  renderSpecGroups();
  renderWorkspace();

  const hasLiveSession = !!(sp.session && sp.session.status !== "exited");
  if (hasLiveSession) return;

  // Draft stage: auto-resume prior drafting conversation if one exists, otherwise start fresh
  if (sp.status === "draft") {
    try {
      const dims = estimateTerminalDims();
      const sess = await api(`/api/specs/${encodeURIComponent(sp.slug)}/session`, {
        method: "POST",
        body: JSON.stringify({ resume: true, ...dims }),
      });
      if (state.selectedSlug === sp.slug) {
        state.selectedSpec.session = sess;
        updateSessionToolbar(sess);
        applyPaneVisibility({ showAgent: true, showDoc: true });
        attachTerminal(sess.session_id);
        if (sess.resumed) {
          showBanner(`已自动恢复 ${sp.code} 的草稿 Claude 会话`, "info");
        }
        await loadSpecs();
      }
    } catch (err) {
      showBanner(`启动草稿 Claude 失败: ${err.message}`, "warn");
    }
    return;
  }

  // In-progress stage: auto-resume the remembered Claude session in Agent-focused primary view
  if (sp.status === "in_progress" && sp.claude_session_id) {
    try {
      const dims = estimateTerminalDims();
      const sess = await api(`/api/specs/${encodeURIComponent(sp.slug)}/session`, {
        method: "POST",
        body: JSON.stringify({ resume: true, ...dims }),
      });
      if (state.selectedSlug === sp.slug) {
        state.selectedSpec.session = sess;
        updateSessionToolbar(sess);
        applyPaneVisibility({ showAgent: true, showDoc: false });
        attachTerminal(sess.session_id);
        showBanner(`已自动恢复 ${sp.code} 的 Claude 会话`, "info");
        await loadSpecs();
      }
    } catch (err) {
      showBanner(`自动恢复会话失败: ${err.message}`, "warn");
    }
  }
}

let lastRenderedDocSlug = null;
let lastRenderedDocContent = null;

function renderMarkdown(mdText, { preserveScroll = false, slug = null } = {}) {
  const renderedEl = document.getElementById("doc-rendered");
  const rawEl = document.getElementById("doc-raw");
  const text = mdText || "";
  if (preserveScroll && slug === lastRenderedDocSlug && text === lastRenderedDocContent) {
    applyDocMode();
    return;
  }

  const prevRenderedScroll = preserveScroll ? renderedEl.scrollTop : 0;
  const prevRawScroll = preserveScroll ? rawEl.scrollTop : 0;

  rawEl.textContent = text;
  if (window.marked && typeof window.marked.parse === "function") {
    renderedEl.innerHTML = window.marked.parse(text, { gfm: true, breaks: false });
  } else {
    renderedEl.textContent = text;
  }
  lastRenderedDocSlug = slug;
  lastRenderedDocContent = text;
  applyDocMode();

  if (preserveScroll) {
    renderedEl.scrollTop = prevRenderedScroll;
    rawEl.scrollTop = prevRawScroll;
  }
}

function applyDocMode() {
  const renderedEl = document.getElementById("doc-rendered");
  const rawEl = document.getElementById("doc-raw");
  const isRendered = state.docMode === "rendered";
  renderedEl.classList.toggle("hidden", !isRendered);
  rawEl.classList.toggle("hidden", isRendered);
  document.getElementById("btn-doc-rendered").classList.toggle("active", isRendered);
  document.getElementById("btn-doc-raw").classList.toggle("active", !isRendered);
}

function renderWorkspaceMetadataAndDoc(sp, { preserveScroll = false } = {}) {
  document.getElementById("ws-code").textContent = sp.code;
  document.getElementById("btn-open-dir").title = `打开项目目录：${sp.project_root_path}`;

  // Stage-specific primary button in topbar:
  //   draft -> 保存 (+ 直接归档) | saved -> 开始执行 (+ 直接归档) | in_progress -> 归档 | archived -> none
  const stageBtn = document.getElementById("btn-stage-action");
  const quickArchiveBtn = document.getElementById("btn-quick-archive");
  if (sp.status === "draft") {
    stageBtn.textContent = "保存";
    stageBtn.className = "btn btn-primary";
    stageBtn.dataset.action = "save";
    quickArchiveBtn.classList.remove("hidden");
  } else if (sp.status === "saved") {
    stageBtn.textContent = "开始执行";
    stageBtn.className = "btn btn-primary";
    stageBtn.dataset.action = "implement";
    quickArchiveBtn.classList.remove("hidden");
  } else if (sp.status === "in_progress") {
    stageBtn.textContent = "归档";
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

  renderMarkdown(sp.content || "", { preserveScroll, slug: sp.slug });
  renderPhasesBar(sp);

  const isArchived = sp.status === "archived" || sp.status === "done";
  const agentToggleBtn = document.getElementById("btn-toggle-agent");
  if (agentToggleBtn) agentToggleBtn.classList.toggle("hidden", isArchived);
}

function specSummaryChanged(cur, summary) {
  if (!cur || !summary) return true;
  if (
    cur.file_mtime_ns !== summary.file_mtime_ns ||
    cur.updated_at !== summary.updated_at ||
    cur.status !== summary.status ||
    cur.title !== summary.title ||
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
  return false;
}

async function refreshSelectedSpec() {
  const slug = state.selectedSlug;
  const cur = state.selectedSpec;
  if (!slug || !cur || cur.slug !== slug) return;

  const summary = state.specs.find((s) => s.slug === slug);
  if (!summary) return;
  if (!specSummaryChanged(cur, summary)) {
    // Still keep toolbar session summary aligned if session metadata drifted
    const prevSess = cur.session;
    const nextSess = summary.session || null;
    if (JSON.stringify(prevSess || null) !== JSON.stringify(nextSess)) {
      cur.session = nextSess;
      updateSessionToolbar(nextSess && nextSess.status !== "exited" ? nextSess : null);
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
  renderWorkspaceMetadataAndDoc(fresh, { preserveScroll: true });
  const hasLiveSession = !!(fresh.session && fresh.session.status !== "exited");
  updateSessionToolbar(hasLiveSession ? fresh.session : null);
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

  const hasLiveSession = !!(sp.session && sp.session.status !== "exited");
  if (hasLiveSession) {
    updateSessionToolbar(sp.session);
    // in_progress defaults to Agent-only primary viewport; draft/saved with live discussion show split
    applyPaneVisibility({ showAgent: true, showDoc: sp.status !== "in_progress" });
    attachTerminal(sp.session.session_id);
  } else {
    updateSessionToolbar(null);
    detachTerminal();
    applyPaneVisibility({ showAgent: false, showDoc: true });
  }
}

function renderPhasesBar(sp) {
  const barEl = document.getElementById("phases-bar");
  const stepperEl = document.getElementById("phases-stepper");
  stepperEl.innerHTML = "";

  if (!sp.phases || sp.phases.length === 0) {
    barEl.classList.add("hidden");
    return;
  }
  barEl.classList.remove("hidden");

  // Determine current active phase: user-picked, or first incomplete phase, or last if all done
  const allDone = sp.phases.every((p) => p.completed);
  const autoCurrent = sp.phases.find((p) => !p.completed) || sp.phases[sp.phases.length - 1];
  const currentId = state.selectedPhaseId || autoCurrent.id;
  const currentPhase = sp.phases.find((p) => p.id === currentId) || autoCurrent;

  const track = document.createElement("div");
  track.className = "stepper-track";

  const summary = document.createElement("span");
  summary.className = "stepper-summary";
  summary.innerHTML = allDone
    ? `共 <strong>${sp.phases.length}</strong> 段 · 已全部完成`
    : `共 <strong>${sp.phases.length}</strong> 段 · 当前 <strong>${escapeHtml(currentPhase.id)}</strong>`;
  track.appendChild(summary);

  sp.phases.forEach((ph, idx) => {
    if (idx > 0) {
      const line = document.createElement("span");
      line.className = "step-line" + (sp.phases[idx - 1].completed ? " done" : "");
      track.appendChild(line);
    }
    const isCurrent = !allDone && ph.id === currentPhase.id;
    const node = document.createElement("button");
    node.type = "button";
    node.className =
      "step-node" + (ph.completed ? " done" : "") + (isCurrent ? " current" : "");
    node.title = `${ph.id}${ph.title ? "：" + ph.title : ""} (${ph.done}/${ph.total})`;
    node.innerHTML = `<span class="step-dot"></span><span>${escapeHtml(ph.id)}</span>`;
    node.addEventListener("click", () => {
      state.selectedPhaseId = ph.id;
      renderPhasesBar(state.selectedSpec);
    });
    track.appendChild(node);
  });

  stepperEl.appendChild(track);

  // When in_progress, provide a clean button on the right to dispatch the marked current phase
  if (sp.status === "in_progress" && !allDone) {
    const goBtn = document.createElement("button");
    goBtn.type = "button";
    goBtn.className = "btn btn-ghost btn-sm";
    goBtn.textContent = `执行 ${currentPhase.id}`;
    goBtn.addEventListener("click", () => {
      goBtn.blur();
      dispatchPhaseToClaude(currentPhase.id);
    });
    stepperEl.appendChild(goBtn);
  }
}

// ── Claude Execution & Resume ────────────────────────────────────────────

async function startClaudeSession({ markInProgress, preserveLayout = false }) {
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
      markInProgress && !sp.claude_session_id
        ? (sp.phases || []).find((p) => !p.completed)
        : null;

    const shouldResume = sp.status !== "archived" && sp.status !== "done";
    const dims = estimateTerminalDims();
    const sess = await api(`/api/specs/${encodeURIComponent(sp.slug)}/session`, {
      method: "POST",
      body: JSON.stringify({
        phase: firstPending ? firstPending.id : null,
        resume: shouldResume,
        ...dims,
      }),
    });
    sp.session = sess;
    if (sess.claude_session_id) sp.claude_session_id = sess.claude_session_id;
    if (preserveLayout) {
      updateSessionToolbar(sess);
      applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
      attachTerminal(sess.session_id);
    } else {
      renderWorkspace();
    }
    if (sess.resumed) {
      showBanner(`已恢复 ${sp.code} 上次的 Claude 会话`, "info");
    } else if (markInProgress) {
      showBanner(`已开始执行 ${sp.code}（进入开发中）`, "info");
    }
    await loadSpecs();
  } catch (err) {
    showBanner(err.message, "error");
  }
}

async function archiveSelectedSpec() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  if (!confirm(`确认归档 ${sp.code}「${sp.title}」？`)) return;
  try {
    const res = await api(`/api/specs/${encodeURIComponent(sp.slug)}/archive`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    reportHookResults(res.hook_results);
    if (state.activeSessionId) {
      const sid = state.activeSessionId;
      await api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" }).catch(() => {});
      disposeTerminal(sid);
    }
    showBanner(`${sp.code} 已归档`, "info");
    await selectSpec(sp.slug);
    await loadSpecs();
  } catch (err) {
    showBanner(err.message, "error");
  }
}

async function handleStageAction() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  const action = document.getElementById("btn-stage-action").dataset.action;

  if (action === "save") {
    try {
      const res = await api(`/api/specs/${encodeURIComponent(sp.slug)}/status`, {
        method: "POST",
        body: JSON.stringify({ status: "saved" }),
      });
      reportHookResults(res.hook_results);
      showBanner(`${sp.code} 已保存进入「创建」`, "info");
      await selectSpec(sp.slug);
      await loadSpecs();
    } catch (err) {
      showBanner(err.message, "error");
    }
  } else if (action === "implement") {
    await startClaudeSession({ markInProgress: true });
  } else if (action === "archive") {
    await archiveSelectedSpec();
  }
}

async function dispatchPhaseToClaude(phaseId) {
  if (!state.selectedSpec) return;
  try {
    const dims = estimateTerminalDims();
    const res = await api(
      `/api/specs/${encodeURIComponent(state.selectedSpec.slug)}/dispatch-phase`,
      { method: "POST", body: JSON.stringify({ phase: phaseId, ...dims }) }
    );
    state.selectedSpec.session = res.session;
    if (res.session.claude_session_id) {
      state.selectedSpec.claude_session_id = res.session.claude_session_id;
    }
    if (res.status) state.selectedSpec.status = res.status;
    renderWorkspaceMetadataAndDoc(state.selectedSpec, { preserveScroll: true });
    updateSessionToolbar(res.session);
    applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
    attachTerminal(res.session.session_id);
    showBanner(`已派发 ${phaseId} 给 Claude 执行`, "info");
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
    const ro = new ResizeObserver(() => scheduleFitTerminal());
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

function createTerminalEntry(sessionId) {
  ensureTerminalResizeObserver();
  const container = document.getElementById("xterm-container");
  const slot = document.createElement("div");
  slot.className = "xterm-slot";
  slot.dataset.sessionId = sessionId;
  container.appendChild(slot);

  const term = new window.Terminal({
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
  });
  const fitAddon = new window.FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(slot);

  const entry = {
    sessionId,
    slot,
    term,
    fitAddon,
    ws: null,
    lastSentCols: 0,
    lastSentRows: 0,
    exited: false,
  };

  term.onData((data) => {
    if (entry.ws && entry.ws.readyState === WebSocket.OPEN) {
      entry.ws.send(JSON.stringify({ type: "input", data }));
    }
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

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/terminal/${sessionId}`);
  entry.ws = ws;

  ws.onopen = () => {
    if (state.activeSessionId === sessionId) {
      fitTerminal();
      term.focus();
    }
  };

  ws.onmessage = (evt) => {
    try {
      const msg = JSON.parse(evt.data);
      if (msg.type === "output" && msg.data) {
        term.write(msg.data);
      } else if (msg.type === "status") {
        // Real-time deterministic status push from Claude Code hooks
        if (state.selectedSpec && state.selectedSpec.session && state.selectedSpec.session.session_id === sessionId) {
          state.selectedSpec.session.status = msg.status;
          state.selectedSpec.session.active_tool = msg.active_tool || null;
          if (msg.claude_session_id) {
            state.selectedSpec.session.claude_session_id = msg.claude_session_id;
            state.selectedSpec.claude_session_id = msg.claude_session_id;
          }
          updateSessionToolbar(state.selectedSpec.session);
        }
        // Sync sidebar dot immediately without waiting for 5s poll
        const specItem = state.specs.find((s) => s.session && s.session.session_id === sessionId);
        if (specItem && specItem.session) {
          specItem.session.status = msg.status;
          renderSpecGroups();
        }
        // When Claude returns to idle after a turn, refresh doc/phases immediately
        if (msg.status === "idle") {
          scheduleIdleSync();
        }
      } else if (msg.type === "exit") {
        entry.exited = true;
        term.write("\r\n\x1b[90m[会话已退出]\x1b[0m\r\n");
        if (state.activeSessionId === sessionId) {
          updateSessionToolbar(null);
        }
        syncAllData();
      }
    } catch {
      term.write(evt.data);
    }
  };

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
  const entry = state.activeSessionId ? state.termPool[state.activeSessionId] : null;
  if (!entry) return;
  const container = document.getElementById("xterm-container");
  if (!container || container.clientWidth <= 0 || container.clientHeight <= 0) return;
  try {
    entry.fitAddon.fit();
    const cols = entry.term.cols;
    const rows = entry.term.rows;
    entry.term.refresh(0, Math.max(0, rows - 1));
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
  if (!entry || (!entry.exited && entry.ws && entry.ws.readyState === WebSocket.CLOSED)) {
    if (entry) disposeTerminal(sessionId);
    entry = createTerminalEntry(sessionId);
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

function updateSessionToolbar(session) {
  const dot = document.getElementById("term-status-dot");
  const text = document.getElementById("term-status-text");
  const startBtn = document.getElementById("btn-start-session");
  const stopBtn = document.getElementById("btn-stop-session");

  const status = state.selectedSpec ? state.selectedSpec.status : "";
  const isArchived = status === "archived" || status === "done";
  const active = !!(session && session.status !== "exited");
  const canResume = !!(status === "in_progress" && state.selectedSpec && state.selectedSpec.claude_session_id);
  startBtn.textContent = canResume ? "恢复会话" : "启动 Claude";

  if (isArchived) {
    dot.className = "status-dot dot-none";
    text.textContent = "已归档";
    startBtn.classList.add("hidden");
    stopBtn.classList.add("hidden");
    return;
  }

  if (active) {
    dot.className = `status-dot dot-${session.status}`;
    let statusLabel;
    if (session.status === "waiting") {
      statusLabel = session.active_tool ? `等待确认 (${session.active_tool})` : "等待确认";
    } else if (session.status === "idle") {
      statusLabel = "待命";
    } else if (session.active_tool) {
      statusLabel = `执行中 · ${session.active_tool}`;
    } else {
      statusLabel = status === "draft" ? "起草中" : session.resumed ? "已恢复" : "运行中";
    }
    text.textContent = `Claude ${statusLabel}`;
    text.title = session.cwd || "";
    startBtn.classList.add("hidden");
    stopBtn.classList.remove("hidden");
  } else {
    dot.className = "status-dot dot-none";
    text.textContent = "Claude 未启动";
    text.title = "";
    startBtn.classList.remove("hidden");
    stopBtn.classList.add("hidden");
  }
}

// ── Create Spec Modal ────────────────────────────────────────────────────

let relatedSearchTimer = null;

function openCreateModal() {
  document.getElementById("create-modal").classList.remove("hidden");
  document.getElementById("create-idea").focus();
}

function closeCreateModal() {
  document.getElementById("create-modal").classList.add("hidden");
}

async function searchRelatedForCreate() {
  const idea = document.getElementById("create-idea").value.trim();
  const listEl = document.getElementById("related-list");
  const countEl = document.getElementById("related-count");
  if (!idea) {
    countEl.textContent = "0 条命中";
    listEl.innerHTML = '<div class="muted">输入想法后自动触发 FTS5 跨项目检索...</div>';
    return;
  }
  const rows = await api(`/api/specs?q=${encodeURIComponent(idea)}&limit=8`);
  countEl.textContent = `${rows.length} 条命中`;
  if (rows.length === 0) {
    listEl.innerHTML = '<div class="muted">未检索到相关历史 Spec，可直接启动创建会话。</div>';
    return;
  }
  listEl.innerHTML = "";
  for (const r of rows) {
    const label = document.createElement("label");
    label.className = "related-item";
    label.innerHTML = `
      <input type="checkbox" class="related-cb" value="${escapeHtml(r.slug)}" checked />
      <div>
        <div><span class="spec-code">${escapeHtml(r.code)}</span> <strong>${escapeHtml(r.title)}</strong></div>
        <div class="muted">${escapeHtml(r.project)} · ${escapeHtml((r.doc_date || "").slice(0, 10))}</div>
      </div>
    `;
    listEl.appendChild(label);
  }
}

async function launchCreateSession() {
  const project = document.getElementById("create-project").value;
  const idea = document.getElementById("create-idea").value.trim();
  const checked = Array.from(document.querySelectorAll(".related-cb:checked")).map((el) => el.value);
  if (!project) {
    showBanner("请先选择目标项目", "warn");
    return;
  }
  try {
    const res = await api("/api/sessions/create-spec", {
      method: "POST",
      body: JSON.stringify({ project, idea, reference_slugs: checked }),
    });
    closeCreateModal();
    document.getElementById("create-idea").value = "";
    // Select the newly materialized draft spec immediately (with its live Claude session in split view)
    state.selectedSlug = res.spec.slug;
    state.selectedSpec = await api(`/api/specs/${encodeURIComponent(res.spec.slug)}`);
    state.selectedSpec.session = res.session;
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
    ? `/api/specs?q=${encodeURIComponent(q.trim())}&limit=15`
    : `/api/specs?limit=15`;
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
  document.querySelector("#palette-modal .modal-backdrop").addEventListener("click", closePalette);

  document.getElementById("create-idea").addEventListener("input", () => {
    clearTimeout(relatedSearchTimer);
    relatedSearchTimer = setTimeout(searchRelatedForCreate, 160);
  });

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
      closePalette();
      closeCreateModal();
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
  document.getElementById("btn-quick-archive").addEventListener("click", archiveSelectedSpec);
  document.getElementById("btn-toggle-agent").addEventListener("click", toggleAgentPane);
  document.getElementById("btn-toggle-doc").addEventListener("click", toggleDocPane);

  document.getElementById("btn-start-session").addEventListener("click", () =>
    startClaudeSession({ markInProgress: false, preserveLayout: true })
  );

  document.getElementById("btn-stop-session").addEventListener("click", async () => {
    if (!state.activeSessionId) return;
    const sid = state.activeSessionId;
    try {
      await api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" });
      disposeTerminal(sid);
      updateSessionToolbar(null);
      if (state.selectedSpec) {
        state.selectedSpec.session = null;
        applyPaneVisibility({ showAgent: false, showDoc: true });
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
}

async function boot() {
  wireEvents();
  await loadProjects();
  await loadSpecs();
  setInterval(async () => {
    if (document.hidden) return;
    await syncAllData({ refreshProjects: true });
  }, 5000);
}

boot();
