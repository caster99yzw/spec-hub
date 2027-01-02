import { state, getSpecSessions, listen } from "../core/state.js?v=76";
import { escapeHtml, showBanner } from "../core/ui.js?v=76";
import { api, readLatest } from "../core/http.js?v=76";
import { disposeTerminal, detachTerminal } from "./terminal.js?v=76";
import { renderWorkspace } from "./workspace.js?v=76";
import { loadSpecs } from "./specs.js?v=76";
import { openGateModal } from "./workflow.js?v=76";

export async function loadProjects({ background = false } = {}) {
  const nextProjects = await readLatest("/api/projects");
  const changed = JSON.stringify(nextProjects) !== JSON.stringify(state.projects);
  if (background && !changed) return;

  state.projects = nextProjects;
  if (
    state.selectedProject &&
    !state.projects.some((p) => p.name === state.selectedProject)
  ) {
    state.selectedProject = "";
    if (background) await loadSpecs({ syncSelected: true });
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
    btn.title = p.name + "\n" + p.root_path;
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

export function closeProjectPicker() {
  const menu = document.getElementById("project-picker-menu");
  const trigger = document.getElementById("project-picker-trigger");
  menu.classList.add("hidden");
  trigger.classList.remove("open");
  trigger.setAttribute("aria-expanded", "false");
}

function openProjectsModal() {
  renderProjectsManageList();
  document.getElementById("projects-modal").classList.remove("hidden");
}

export function closeProjectsModal() {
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
              state.selection++;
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

export function wireProjects() {
  listen(document.getElementById("project-picker-trigger"), "click", (e) => {
    e.stopPropagation();
    toggleProjectPicker();
  });
  listen(document.getElementById("project-filter-input"), "input", (e) => {
    renderProjectPickerList(e.target.value);
  });
  listen(document, "click", (e) => {
    const picker = document.getElementById("project-picker");
    if (!picker.contains(e.target)) closeProjectPicker();
  });
  listen(document.getElementById("btn-manage-projects"), "click", openProjectsModal);
  listen(document.getElementById("btn-empty-projects"), "click", openProjectsModal);
  listen(document.getElementById("btn-close-projects"), "click", closeProjectsModal);
  listen(document.getElementById("btn-pick-project-dir"), "click", handlePickProjectDir);
  listen(document.getElementById("new-proj-path"), "input", syncDerivedProjectName);
  listen(document.getElementById("new-proj-name"), "input", (e) => {
    e.target.dataset.autoDerived = e.target.value.trim() ? "0" : "";
  });
  listen(document.getElementById("btn-add-project"), "click", handleAddProject);
  listen(document.querySelector("#projects-modal .modal-backdrop"), "click", closeProjectsModal);
}
