import { state, upsertSpecSession, listen } from "../core/state.js?v=72";
import { escapeHtml, showBanner } from "../core/ui.js?v=72";
import { api, restoreOnce } from "../core/http.js?v=72";
import { estimateTerminalDims, attachTerminal } from "./terminal.js?v=72";
import { applyPaneVisibility } from "./workspace.js?v=72";
import { loadSpecs } from "./specs.js?v=72";
import { renderTerminalTabs, switchTerminalTab } from "./tabs.js?v=72";

const pendingLaunches = new Set();
const verifyModal = {
  generation: 0,
  loading: false,
  repos: [],
  selectedProjects: new Set(),
  selectedCases: new Set(),
  requestSeq: 0,
};

export async function restoreVerifySessionsForSpec(sp, { current, showAgentIfRestored = false } = {}) {
  if (!sp || sp.kind === "lesson" || sp.status === "archived" || sp.status === "done") return 0;
  if (!sp.resumable_verify_count) return 0;
  try {
    const dims = estimateTerminalDims();
    const res = await restoreOnce(`/api/specs/${encodeURIComponent(sp.slug)}/verify-sessions/restore`, dims);
    const restored = (res && Array.isArray(res.sessions) ? res.sessions : []);
    if (restored.length === 0) return 0;
    if (current()) {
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
    if (!current()) return 0;
    showBanner(`自动恢复验证会话失败: ${err.message}`, "warn");
    return 0;
  }
}

async function openVerifyModal() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  if (sp.kind === "lesson" || sp.status === "archived" || sp.status === "done") return;

  document.getElementById("verify-modal").classList.remove("hidden");
  await loadVerifyWorkspaceContext();
}

export function closeVerifyModal() {
  const modal = document.getElementById("verify-modal");
  if (modal.classList.contains("hidden")) return;
  modal.classList.add("hidden");
  verifyModal.generation++;
  verifyModal.requestSeq++;
  verifyModal.loading = false;
  verifyModal.repos = [];
  verifyModal.selectedProjects.clear();
  verifyModal.selectedCases.clear();
  document.getElementById("verify-note").value = "";
  updateVerifyLaunchButton();
}

async function loadVerifyWorkspaceContext() {
  const sp = state.selectedSpec;
  if (!sp) return;
  const projContainer = document.getElementById("verify-projects-list");
  const casesEl = document.getElementById("verify-cases-list");
  const seq = ++verifyModal.requestSeq;
  verifyModal.loading = true;

  projContainer.innerHTML = '<div class="muted">正在递归扫描本项目及子项目的 Git Diff...</div>';
  casesEl.innerHTML = '<div class="muted">正在加载常驻 verify/*.md...</div>';
  updateVerifyLaunchButton();

  try {
    const ctx = await api(`/api/specs/${encodeURIComponent(sp.slug)}/verify-context`);
    if (seq !== verifyModal.requestSeq || state.selectedSlug !== sp.slug) return;

    const repos = (ctx && Array.isArray(ctx.repos) ? ctx.repos : []);
    verifyModal.repos = repos;

    // Auto-check repos with actual git uncommitted changes; if all clean, default to root project
    const dirtyRepos = repos.filter((r) => r.dirty);
    if (dirtyRepos.length > 0) {
      verifyModal.selectedProjects = new Set(dirtyRepos.map((r) => r.name));
    } else if (repos.length > 0) {
      verifyModal.selectedProjects = new Set([repos[0].name]);
    } else {
      verifyModal.selectedProjects = new Set([sp.project]);
    }

    const validKeys = new Set();
    for (const r of repos) {
      if (verifyModal.selectedProjects.has(r.name)) {
        for (const v of r.verifies || []) {
          validKeys.add(`${r.name}:${v.name}`);
        }
      }
    }
    for (const k of Array.from(verifyModal.selectedCases)) {
      if (!validKeys.has(k)) verifyModal.selectedCases.delete(k);
    }

    renderVerifyProjectsList();
    renderVerifyCasesList();
  } catch (err) {
    if (seq !== verifyModal.requestSeq || state.selectedSlug !== sp.slug) return;
    projContainer.innerHTML = `<div class="muted">检测失败：${escapeHtml(err.message)}</div>`;
    casesEl.innerHTML = "";
    verifyModal.selectedCases.clear();
  } finally {
    if (seq === verifyModal.requestSeq) {
      verifyModal.loading = false;
      updateVerifyLaunchButton();
    }
  }
}

function renderVerifyProjectsList() {
  const container = document.getElementById("verify-projects-list");
  container.innerHTML = "";

  const repos = verifyModal.repos;
  if (repos.length === 0) {
    container.innerHTML = '<div class="muted">未发现工作区目录</div>';
    return;
  }

  for (const r of repos) {
    const checked = verifyModal.selectedProjects.has(r.name);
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
      if (cb.checked) verifyModal.selectedProjects.add(r.name);
      else verifyModal.selectedProjects.delete(r.name);
      chip.classList.toggle("checked", cb.checked);
      const allowedRepos = verifyModal.selectedProjects;
      for (const k of Array.from(verifyModal.selectedCases)) {
        const projName = k.slice(0, k.indexOf(":"));
        if (!allowedRepos.has(projName)) verifyModal.selectedCases.delete(k);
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
  const count = verifyModal.selectedCases.size;
  const btn = document.getElementById("btn-launch-verify");
  btn.disabled = !count || verifyModal.loading || pendingLaunches.has(state.selectedSlug);
  btn.textContent = count > 1 ? `启动验证 (${count})` : "启动验证";
}

function renderVerifyCasesList() {
  const listEl = document.getElementById("verify-cases-list");
  listEl.innerHTML = "";
  const selectedRepos = verifyModal.repos.filter((r) =>
    verifyModal.selectedProjects.has(r.name)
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
      cb.checked = verifyModal.selectedCases.has(key);
      cb.addEventListener("change", () => {
        if (cb.checked) verifyModal.selectedCases.add(key);
        else verifyModal.selectedCases.delete(key);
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
  if (!sp || verifyModal.loading || pendingLaunches.has(sp.slug)) return;
  const selection = state.selection;
  const generation = verifyModal.generation;
  const verifies = Array.from(verifyModal.selectedCases).map((key) => {
    const idx = key.indexOf(":");
    return { project: key.slice(0, idx), name: key.slice(idx + 1) };
  });
  if (verifies.length === 0) {
    showBanner("请至少选择一个验证项", "warn");
    return;
  }
  const changedProjects = Array.from(verifyModal.selectedProjects);
  const note = document.getElementById("verify-note").value.trim();
  const dims = estimateTerminalDims();
  pendingLaunches.add(sp.slug);
  updateVerifyLaunchButton();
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
    if (state.selection !== selection || verifyModal.generation !== generation) {
      return await loadSpecs({ syncSelected: true });
    }
    closeVerifyModal();
    const created = res.sessions || [];
    for (const s of created) {
      upsertSpecSession(state.selectedSpec, s);
    }
    if (created.length > 0) {
      applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
      switchTerminalTab(created[0].session_id);
      showBanner(`已启动 ${created.length} 个独立 Verify 验证会话`, "info");
    }
    await loadSpecs();
  } catch (err) {
    showBanner(`启动验证失败: ${err.message}`, "error");
  } finally {
    pendingLaunches.delete(sp.slug);
    updateVerifyLaunchButton();
  }
}

export function wireVerify() {
  listen(document.getElementById("btn-open-verify"), "click", openVerifyModal);
  listen(document.getElementById("btn-refresh-verify-diff"), "click", loadVerifyWorkspaceContext);
  listen(document.getElementById("btn-close-verify"), "click", closeVerifyModal);
  listen(document.getElementById("btn-cancel-verify"), "click", closeVerifyModal);
  listen(document.getElementById("btn-launch-verify"), "click", launchVerifySessions);
  listen(document.querySelector("#verify-modal .modal-backdrop"), "click", closeVerifyModal);
}
