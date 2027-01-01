import { state, upsertSpecSession, aggregateSpecStatus, listen } from "../core/state.js?v=54";
import { escapeHtml, showBanner, reportHookResults } from "../core/ui.js?v=54";
import { api } from "../core/http.js?v=54";
import { attachTerminal, estimateTerminalDims } from "./terminal.js?v=54";
import { applyPaneVisibility } from "./workspace.js?v=54";
import { loadSpecs, refreshAfterWrite } from "./specs.js?v=54";
import { renderWorkspaceMetadataAndDoc } from "./document.js?v=54";
import { archiveSelectedSpecWithGate } from "./archive.js?v=54";
import { renderTerminalTabs } from "./tabs.js?v=54";

const gateModal = {
  onForce: null,
};

export function renderPhasesBar(sp) {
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

export function openGateModal({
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
  gateModal.onForce = onForce;
  document.getElementById("gate-modal").classList.remove("hidden");
  if (hasInput && inputEl) {
    setTimeout(() => {
      inputEl.focus();
      inputEl.select();
    }, 20);
  }
}

export function closeGateModal() {
  gateModal.onForce = null;
  document.getElementById("gate-modal").classList.add("hidden");
}

async function confirmForceGate() {
  const fn = gateModal.onForce;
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

const pendingSaves = new Set();

async function executeSaveSpec(sp) {
  if (pendingSaves.has(sp.slug)) return;
  pendingSaves.add(sp.slug);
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
    await refreshAfterWrite(sp.slug, res);
  } catch (err) {
    showBanner(err.message, "error");
  } finally {
    pendingSaves.delete(sp.slug);
  }
}

async function handleStageAction() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  const action = document.getElementById("btn-stage-action").dataset.action;

  if (action === "save") {
    if (pendingSaves.has(sp.slug)) return;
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
    if (sp.status !== "saved") return;
    const phaseId = state.selectedPhaseId || sp.phases?.find(p => !p.completed)?.id;
    if (!phaseId) return showBanner("没有可执行的阶段", "error");
    await dispatchPhaseToAgent(phaseId);
  } else if (action === "archive") {
    await archiveSelectedSpecWithGate();
  }
}

const pendingDispatches = new Set();

async function dispatchPhaseToAgent(phaseId, repeat = false) {
  const sp = state.selectedSpec;
  if (!sp || pendingDispatches.has(sp.slug)) return;
  const wf = sp.workflow || {};
  if (!repeat && wf.wf === phaseId && wf.task === "exec") {
    openGateModal({
      title: "重新执行 " + phaseId,
      subtitle: "已有派发记录，请先核对终端，避免重复执行。",
      issues: [],
      forceLabel: "确认重新执行",
      onForce: () => {
        if (state.selectedSpec?.slug === sp.slug && state.selectedSpec.workflow?.version === wf.version) {
          return dispatchPhaseToAgent(phaseId, true);
        }
        showBanner("工作流已变化，请重新核对", "error");
      },
    });
    return;
  }
  const selection = state.selection;
  pendingDispatches.add(sp.slug);
  try {
    const res = await api(`/api/specs/${encodeURIComponent(sp.slug)}/dispatch-phase`, {
      method: "POST",
      body: JSON.stringify({ phase: phaseId, version: wf.version, repeat, ...estimateTerminalDims() }),
    });
    if (state.selection !== selection) return;
    const current = state.selectedSpec;
    upsertSpecSession(current, res.session);
    state.activeTabBySpec[sp.slug] = "main";
    if (res.session.claude_session_id) current.claude_session_id = res.session.claude_session_id;
    if (res.session.thread_id) current.codex_thread_id = res.session.thread_id;
    current.status = res.status;
    current.workflow = res.workflow;
    renderWorkspaceMetadataAndDoc(current, { preserveScroll: true });
    renderTerminalTabs();
    applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
    attachTerminal(res.session.session_id);
    showBanner(`已派发 ${phaseId} 给当前 Agent 执行`, "info");
    reportHookResults(res.hook_results);
  } catch (err) {
    showBanner(err.message, "error");
  } finally {
    pendingDispatches.delete(sp.slug);
    await loadSpecs({ syncSelected: true });
  }
}

export function wireWorkflow() {
  listen(document.getElementById("btn-stage-action"), "click", handleStageAction);
  listen(document.getElementById("btn-close-gate"), "click", closeGateModal);
  listen(document.getElementById("btn-cancel-gate"), "click", closeGateModal);
  listen(document.getElementById("btn-force-gate"), "click", confirmForceGate);
  listen(document.querySelector("#gate-modal .modal-backdrop"), "click", closeGateModal);
}
