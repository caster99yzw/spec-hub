import { state, upsertSpecSession, isSideTabSession, listen } from "../core/state.js?v=76";
import { escapeHtml, showBanner, reportHookResults } from "../core/ui.js?v=76";
import { api } from "../core/http.js?v=76";
import { attachTerminal, estimateTerminalDims, closeTerminalSockets, reconnectActiveTerminals } from "./terminal.js?v=76";
import { applyPaneVisibility, selectSpec } from "./workspace.js?v=76";
import { loadSpecs, refreshAfterWrite } from "./specs.js?v=76";
import { renderWorkspaceMetadataAndDoc } from "./document.js?v=76";
import { archiveSelectedSpecWithGate, checkArchiveGate } from "./archive.js?v=76";
import { renderTerminalTabs, switchTerminalTab } from "./tabs.js?v=76";

const gateModal = {
  onForce: null,
};

const blockedTasks = new Set(["review", "max_rounds", "escalated", "interrupted"]);
const pendingDispatches = new Map();

// Mirror dispatch_target for presentation. The server validates again under the workflow lock.
function needsHandoff(sp) {
  return sp.status === "in_progress" && (sp.session?.mode === "create" ||
    (sp.session?.recovery_version != null && sp.session.recovery_version === sp.workflow?.version));
}

function phasePlan(sp) {
  const phases = sp.phases || [];
  const wf = sp.workflow || {};
  const active = wf.task !== "passed" && wf.wf?.startsWith("P") ? wf.wf : null;
  const pending = phases.find(p => !p.completed);
  const current = sp.status === "archived" ? null : active || pending?.id;
  let reason = "";
  if (current && phases.filter(p => p.id === current).length !== 1) reason = "当前阶段缺失或重复，请检查文档";
  else if (!phases.length) reason = "没有可执行的阶段";
  else if (!current) reason = "所有阶段均已完成";
  return {current, reason, blocked: blockedTasks.has(wf.task)};
}

function reviewTarget(sp) {
  const wf = sp.workflow || {};
  const main = sp.session;
  if (main?.status !== "waiting" && (!blockedTasks.has(wf.task) || (wf.task === "review" && !wf.gate_reason))) return;
  if (!main?.session_id || main.spec_slug !== sp.slug || main.status === "exited" ||
      state.termPool[main.session_id]?.exited || sp.archive_job || ["archived", "done"].includes(sp.status)) return;
  const live = (sp.sessions || []).filter(s => !isSideTabSession(s) && s.status !== "exited");
  if (live.length !== 1 || live[0].session_id !== main.session_id || live[0].spec_slug !== sp.slug) return;
  if (state.showAgent && state.activeSessionId === main.session_id) return;
  return main.session_id;
}

function gateKey(sp) {
  const w = sp.workflow || {};
  return JSON.stringify([sp.slug, sp.status, w.version, w.wf, w.task, w.review_round, w.gate_reason]);
}

// Confirmation dialogs can outlive a selection, a document edit or a review transition.
export function stageConfirmation(sp, action, recover = false, allowInterrupted = false) {
  const selection = state.selection;
  const key = gateKey(sp);
  const sessionId = sp.session?.session_id;
  const matches = item => item && item.id === sp.id && gateKey(item) === key &&
    item.file_mtime_ns === sp.file_mtime_ns && item.content === sp.content &&
    JSON.stringify(item.archive_job) === JSON.stringify(sp.archive_job);
  return async (...args) => {
    if (selection !== state.selection) return;
    let fresh;
    try {
      fresh = await api("/api/specs/" + encodeURIComponent(sp.slug));
    } catch (error) {
      if (selection === state.selection) showBanner(error.message, "error");
      return;
    }
    if (selection !== state.selection) return;
    if (!matches(state.selectedSpec) || !matches(fresh) ||
        (recover ? !needsHandoff(fresh) || fresh.session.session_id !== sessionId
                 : blockedTasks.has(fresh.workflow?.task) && !(allowInterrupted && fresh.workflow.task === 'interrupted')) ||
        pendingDispatches.has(sp.slug)) {
      showBanner("文档或工作流已变化，请重新核对", "warn");
      // A replacement may preserve the timestamp and every field in the list summary.
      if (fresh.content !== sp.content) await refreshAfterWrite(sp.slug);
      else await loadSpecs({syncSelected:true});
      return;
    }
    return action(fresh, ...args);
  };
}

export function updateLocateButton() {
  const button = document.getElementById("locate-session");
  if (!button) return;
  const sp = state.selectedSpec;
  const id = sp && reviewTarget(sp);
  button.classList.toggle("hidden", !id);
  if (!id) return;
  const key = gateKey(sp);
  const selection = state.selection;
  const waiting = sp.session?.status === "waiting";
  button.onclick = async () => {
    const foreground = state.activeSessionId;
    const visible = state.showAgent;
    button.disabled = true;
    const valid = item => item && gateKey(item) === key && reviewTarget(item) === id &&
      (item.session?.status === "waiting") === waiting;
    try {
      const fresh = await api("/api/specs/" + encodeURIComponent(sp.slug));
      if (state.selection !== selection || foreground !== state.activeSessionId || visible !== state.showAgent) return;
      if (!valid(state.selectedSpec) || !valid(fresh)) {
        button.classList.add("hidden");
        await loadSpecs({syncSelected:true});
        return;
      }
      applyPaneVisibility({showAgent:true, showDoc:state.showDoc});
      switchTerminalTab("main");
    } catch {
      button.classList.add("hidden");
      if (state.selection === selection) showBanner("无法核实关联会话，请刷新后重试", "warn");
    } finally {
      button.disabled = false;
    }
  };
}

function resultLines(sp) {
  const wf = sp.workflow || {};
  const lines = (wf.checks || []).map(c =>
    [c.phase, c.waived ? "已调整范围" : c.required ? "必验" : "可选", c.name, c.status, c.evidence].join(" · "));
  for (const phase of sp.phases || []) {
    if (sp.status === "archived" || phase.id === wf.wf) {
      lines.push(...phase.todos.map(t => [phase.id, t.checked ? "已完成" : "待完成", t.text].join(" · ")));
    }
  }
  if (sp.ext_data?.distill_error) lines.push(sp.ext_data.distill_error);
  if (sp.ext_data?.forced_archive) lines.unshift("强制归档，未发布");
  if (sp.applied_defaults) lines.push(...sp.applied_defaults);
  if (wf.progress) lines.unshift(wf.progress);
  if (!lines.length) lines.push("尚未收到阶段结果");
  if (wf.review_round) lines.push("第 " + wf.review_round + "/" + wf.max_rounds + " 轮审查");
  if (wf.last_next_cmd) lines.push(wf.last_next_cmd);
  const release = sp.ext_data?.release;
  if (release) lines.push([release.local ? "仅本地提交" : "远端已核验", release.branch, release.commit, release.tag].filter(Boolean).join(" · "));
  return lines;
}

function viewResults(sp) {
  openGateModal({
    title: sp.status === "archived" ? "归档结果" : "查看结果",
    subtitle: sp.title,
    issues: resultLines(sp), forceLabel: "关闭", forceVariant: "primary",
  });
  const wf = sp.workflow;
  const index = sp.phases?.findIndex(p => p.id === wf.wf);
  const next = index >= 0 && sp.phases[index + 1];
  if (sp.status === "in_progress" && !sp.archive_job && checkArchiveGate(sp).length &&
      (!blockedTasks.has(wf.task) || wf.task === "interrupted")) {
    const exception = document.getElementById("btn-force-consequences");
    exception.classList.remove("hidden");
    exception.onclick = stageConfirmation(sp, archiveSelectedSpecWithGate, false, true);
  }
  if (sp.status !== "in_progress" || !sp.session || !["exec", "review"].includes(wf.task)
      || wf.scheduled?.phase || !next || !next.total || next.completed) return;
  const schedule = document.getElementById("btn-archive-only");
  schedule.classList.remove("hidden");
  schedule.textContent = "安排通过后执行 " + next.id;
  schedule.onclick = () => openGateModal({
    title: wf.wf + " 通过后执行 " + next.id,
    subtitle: next.title + "。仅限这一阶段，不含提交或发布。可在执行前撤回，暂停或更换会话后失效。",
    issues: next.todos.map(t => t.text),
    forceLabel: "确认安排 " + next.id, forceVariant: "primary",
    onForce: () => controlWorkflow(sp, "schedule", wf.version, sp.session.session_id,
      {name: next.id, content: sp.content}),
  });
}

function decideCheck(sp, item) {
  const {version} = sp.workflow;
  const {content, session} = sp;
  const decide = action => controlWorkflow(sp, action, version, session.session_id,
    {name: item.name, content});
  openGateModal({
    title: "还需核对 · " + item.name,
    subtitle: item.evidence + "。建议保留要求，环境就绪后只补缺项和受影响的检查。",
    issues: resultLines(sp), forceLabel: item.waiting ? "关闭" : "等待补验",
    forceVariant: "primary", onForce: item.waiting ? null : () => decide("wait"),
  });
  const adjust = document.getElementById("btn-archive-only");
  adjust.classList.remove("hidden");
  adjust.textContent = "查看调整建议";
  adjust.onclick = () => openGateModal({
    title: "调整当前任务的交付范围",
    subtitle: "仅影响 " + sp.code + " 的 " + item.phase + "，不修改全局标准。",
    issues: ["原要求 · " + item.name + " 必须通过", "调整后 · 取消这一项必验，仍需按新范围复核",
      "剩余风险 · " + item.name + " 仍为" + item.status + "，" + item.evidence],
    forceLabel: "确认调整范围", onForce: () => decide("waive"),
  });
}

async function controlWorkflow(sp, action, version, sessionId, extra = {}) {
  if (pendingDispatches.has(sp.slug)) return;
  if (state.selectedSlug !== sp.slug) return;
  const selection = state.selection;
  pendingDispatches.set(sp.slug, sp.workflow.wf);
  try {
    const wf = await api(`/api/specs/${encodeURIComponent(sp.slug)}/workflow/control`, {
      method: "POST",
      body: JSON.stringify({ action, version, session_id: sessionId, ...extra }),
    });
    if (selection === state.selection) showBanner(wf.last_message, "info");
  } catch (error) {
    if (selection === state.selection) showBanner(error.status ? error.message : "送达未知，请核对主会话", "warn");
  } finally {
    pendingDispatches.delete(sp.slug);
    await loadSpecs({ syncSelected: true });
  }
}

export function renderPhasesBar(sp) {
  const bar = document.getElementById("phases-bar");
  const steps = document.getElementById("phases-stepper");
  bar.classList.remove("hidden");
  const previous = steps.querySelector(".stepper-track");
  const same = previous?.dataset.slug === sp?.slug;
  const offset = same ? previous.scrollLeft : 0;
  const previousCurrent = previous?.querySelector(".current")?.dataset.phaseId;
  steps.replaceChildren();
  if (!sp) return bar.classList.add("hidden");
  const wf = sp.workflow || {};
  const phases = sp.kind === "lesson" ? [] : sp.phases || [];
  const {current, reason, blocked} = phasePlan(sp);
  const sending = pendingDispatches.get(sp.slug);
  const stage = document.getElementById("btn-stage-action");
  const saved = sp.status === "saved" && sp.kind !== "lesson";
  const running = sp.status === "in_progress" && sp.kind !== "lesson";
  const paused = sp.archive_job?.state === "paused";
  const checks = wf.checks || [];
  const unverified = c => ["未验证", "失败"].includes(c.status);
  const gaps = checks.filter(c => c.required && !c.waived && unverified(c));
  const optional = checks.filter(c => !c.required && unverified(c)).length;
  const waitingPermission = sp.session?.status === "waiting";
  const archiveIssue = running && !sp.archive_job ? checkArchiveGate(sp)[0] || "" : "";
  stage.removeAttribute("title");
  stage.removeAttribute("aria-description");
  if (saved || running || sp.status === "draft") {
    stage.disabled = !!sending || blocked || !!archiveIssue || ["reviewing", "publishing"].includes(sp.archive_job?.state)
      || (saved && !!reason);
    document.getElementById("btn-quick-archive").disabled = blocked || !!sending;
  }
  if (saved) stage.textContent = sending ? "正在启动实施会话…" : "开始执行" + (reason ? "" : " " + current);
  if (running) {
    stage.className = stage.disabled ? "btn btn-outline" : "btn btn-primary";
  }
  if (phases.length) {
    const track = document.createElement("div");
    track.className = "stepper-track";
    track.dataset.slug = sp.slug;
    for (const ph of phases) {
      const node = document.createElement("div");
      node.className = "step-node" + (ph.id === current ? " current" : "");
      node.dataset.phaseId = ph.id;
      if (ph.id === current) node.setAttribute("aria-current", "step");
      node.title = ph.id + " " + (ph.title || "") + " " + ph.done + "/" + ph.total;
      node.innerHTML = `<strong>${ph.id === current ? "当前 " : ""}${escapeHtml(ph.id)}</strong>
        <span>${escapeHtml(ph.title)}</span> ${ph.done}/${ph.total}`;
      track.append(node);
    }
    steps.append(track);
    track.scrollLeft = offset;
    if (!same || previousCurrent !== current) {
      track.querySelector(".current")?.scrollIntoView({block:"nearest", inline:"nearest"});
    }
    if (running && (!blocked || needsHandoff(sp)) && !sp.archive_job && (current || sending)) {
      const go = document.createElement("button");
      go.className = "btn btn-sm " + (wf.task === "exec" ? "btn-ghost" : "btn-primary");
      if (needsHandoff(sp)) go.textContent = sending ? "正在启动实施会话…" : "启动实施会话";
      else go.textContent = sending ? "正在派发 " + sending + "…" : (wf.task === "exec" ? "重新执行 " : "执行 ") + (current || "");
      go.disabled = !!reason || !!sending;
      go.onclick = () => dispatchPhaseToAgent(current);
      steps.append(go);
    }
  }
  if (wf.wf && (running || sp.status === "draft") && !sp.archive_job && !needsHandoff(sp)
      && sp.session && sp.session.status !== "exited" && wf.task !== "escalated" && (blocked || wf.task === "exec")) {
    const action = wf.task === "review" || wf.task === "exec" ? "pause" : wf.resume_action || "resume";
    const button = document.createElement("button");
    button.className = "btn btn-sm " + (action === "pause" ? "btn-ghost" : "btn-primary");
    button.dataset.workflowAction = action;
    button.textContent = {pause: "暂停", resume: wf.review_round ? "继续复核" : "继续执行",
      recheck: "继续复核", repair: "继续整改", verify: "核对送达"}[action];
    button.disabled = !!sending || (waitingPermission && action !== "pause");
    if (gaps.length && action === "resume") button.textContent = "继续补验";
    const sessionId = sp.session.session_id;
    button.onclick = () => {
      if (action !== "verify") return controlWorkflow(sp, action, wf.version, sessionId);
      openGateModal({
        title: "核对主会话及已产生的结果",
        subtitle: "操作仍在运行或结果不确定时，请关闭并查看终端。只有确认指令未执行后才能继续。",
        forceLabel: "确认未执行，继续", onForce: () =>
          controlWorkflow(sp, action, wf.version, sessionId, {content: sp.content}),
      });
    };
    steps.append(button);
  }
  if (wf.task === "interrupted" && sp.session && !waitingPermission) {
    for (const gap of gaps) {
      const choice = document.createElement("button");
      choice.className = "btn btn-sm btn-outline";
      choice.textContent = (gap.waiting ? "等待补验" : "查看选择") + (gaps.length > 1 ? " · " + gap.name : "");
      choice.onclick = () => decideCheck(sp, gap);
      steps.append(choice);
    }
  }
  if (wf.scheduled?.phase && sp.session) {
    const revoke = document.createElement("button");
    revoke.className = "btn btn-sm btn-outline";
    revoke.textContent = wf.scheduled.session === sp.session.session_id
      ? wf.wf + " 通过后将执行 " + wf.scheduled.phase + " · 撤回" : "安排已失效 · 清除";
    revoke.onclick = () => controlWorkflow(sp, "revoke", wf.version, sp.session.session_id);
    steps.append(revoke);
  }
  if (sp.status === "archived" && paused && !sp.ext_data?.release?.local && !sp.ext_data?.forced_archive) {
    const verify = document.createElement("button");
    verify.className = "btn btn-sm btn-outline";
    verify.textContent = "核对外部交付";
    verify.onclick = async () => {
      verify.disabled = true;
      try {
        await api("/api/specs/" + encodeURIComponent(sp.slug) + "/reconcile",
          {method:"POST", body:JSON.stringify({content:sp.content})});
        await loadSpecs({syncSelected:true});
      } catch (err) { showBanner(err.message, "error"); verify.disabled = false; }
    };
    steps.append(verify);
  }
  if (["failed", "paused"].includes(sp.ext_data?.distillation)) {
    const retry = document.createElement("button");
    retry.className = "btn btn-sm btn-outline";
    retry.textContent = sp.ext_data.distillation === "paused" ? "继续提炼" : "重试提炼";
    retry.title = sp.ext_data.distill_error;
    retry.onclick = async () => {
      retry.disabled = true;
      try {
        await api("/api/specs/" + encodeURIComponent(sp.slug) + "/distill", {method:"POST"});
        await loadSpecs({syncSelected:true});
      } catch (err) { showBanner(err.message, "error"); retry.disabled = false; }
    };
    steps.append(retry);
    if (sp.ext_data.distill_lesson) {
      const record = document.createElement("button");
      record.className = "btn btn-sm btn-ghost";
      record.textContent = "查看提炼记录";
      record.onclick = () => selectSpec(sp.ext_data.distill_lesson);
      steps.append(record);
    }
  }
  if (archiveIssue || sp.applied_defaults?.length || checks.length || wf.progress || sp.status === "archived" || sp.ext_data?.release || wf.review_round || (running && wf.task === "exec")) {
    const results = document.createElement("button");
    results.className = "btn btn-sm btn-ghost";
    results.textContent = sp.status === "archived" ? "归档结果" : "查看结果";
    results.onclick = () => viewResults(sp);
    steps.append(results);
  }
  const task = {exec: wf.last_verdict === "pending" ? wf.last_message : "执行中", review:"审查中", escalated:"等待人工确认", interrupted:"已暂停",
    max_rounds:"审查轮次已用完", passed:sp.kind === "lesson" ? "自检通过" : "审查通过"}[wf.task];
  const round = wf.review_round && wf.max_rounds ? `第 ${wf.review_round}/${wf.max_rounds} 轮审查` : "";
  const problem = sp.archive_job?.error || (["failed", "paused"].includes(sp.ext_data?.distillation) && sp.ext_data.distill_error) || wf.gate_reason || (blocked && wf.task !== "review" ? wf.last_message : "");
  const hint = !blocked && (saved || (running && (current || !phases.length))) ? reason : "";
  const waiting = waitingPermission ? "主会话等待确认，请在原生终端处理权限" : "";
  let archiveHint = "";
  if (running && stage.disabled) {
    const cause = sending ? "正在派发 " + sending : blocked ? problem || task : archiveIssue || stage.textContent;
    stage.title = "暂不可归档：" + cause;
    stage.setAttribute("aria-description", stage.title);
    archiveHint = blocked ? "暂不可归档" : stage.title;
  }
  const phase = phases.find(p => p.id === current);
  const goal = running && phase && !archiveHint.includes(phase.title)
    ? [wf.task === "passed" ? "下一步" : "当前目标", phase.id, phase.title].join(" ") : "";
  const summary = wf.task === "passed" && running && !stage.disabled && !sp.archive_job ? "可归档" : "";
  const message = needsHandoff(sp) ? "实施尚待核对，请检查草稿记录" : [
    goal, blocked ? round : "", wf.last_verdict === "uncertain" ? "等待核对" : task, problem, waiting, wf.progress, summary,
    optional ? optional + " 项可选观察未通过或未做，不阻塞归档" : "", hint,
    archiveHint]
    .filter(Boolean).join(" · ");
  if (message) {
    const note = document.createElement("div");
    note.className = "feedback-banner " + (problem || hint || (blocked && wf.task !== "review") ? "warn" : "info");
    note.dataset.wf = wf.wf || "";
    note.dataset.task = wf.task;
    note.textContent = message;
    if (wf.last_next_cmd) note.title = wf.last_next_cmd;
    const button = document.createElement("button");
    button.id = "locate-session";
    button.className = "btn btn-ghost btn-sm";
    button.textContent = "定位到会话";
    note.append(button);
    steps.append(note);
    updateLocateButton();
  }
  bar.classList.toggle("hidden", !steps.childElementCount);
}

const TEMPLATE_PLACEHOLDER_PATTERNS = [
  { re: /<(谁在什么情况下|希望获得什么体验|包含、不包含、保留|触发条件、操作与反馈|用户看到什么|从起点到结果|对应需求和可观察的结果)/, label: "需求或阶段结果仍包含模板提示" },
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
  const secondary = document.getElementById("btn-archive-only");
  const consequences = document.getElementById("btn-force-consequences");
  consequences.classList.add("hidden");
  consequences.onclick = null;
  secondary.classList.add("hidden");
  secondary.textContent = "仅归档";
  secondary.onclick = null;
  const forceBtn = document.getElementById("btn-force-gate");
  forceBtn.textContent = forceLabel;
  forceBtn.className = `btn btn-${forceVariant === "primary" ? "primary" : "danger"}`;
  forceBtn.disabled = false;
  const cancel = document.getElementById("btn-cancel-gate");
  cancel.classList.toggle("hidden", !onForce);
  gateModal.onForce = onForce;
  const dialog = document.getElementById("gate-modal");
  dialog.classList.remove("hidden");
  if (!dialog.open) dialog.showModal();
  const target = hasInput ? inputEl : onForce ? cancel : forceBtn;
  target.focus();
  if (hasInput) inputEl.select();
}

export function closeGateModal() {
  gateModal.onForce = null;
  const dialog = document.getElementById("gate-modal");
  dialog.close();
  dialog.classList.add("hidden");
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
      // Finish the WebSocket close handshake before WebView2 tears down the transport.
      await closeTerminalSockets();
      try {
        const result = await api("/api/app/confirm-close", {method:"POST"});
        if (!result.ok) throw new Error("未能关闭窗口");
      } catch (error) {
        reconnectActiveTerminals();
        showBanner(error.message, "error");
      }
    },
  });
};

const pendingSaves = new Set();

async function executeSaveSpec(sp) {
  if (pendingSaves.has(sp.slug)) return;
  pendingSaves.add(sp.slug);
  const selection = state.selection;
  try {
    const res = await api(`/api/specs/${encodeURIComponent(sp.slug)}/status`, {
      method: "POST",
      body: JSON.stringify({ status: "saved", content: sp.content, version: sp.workflow?.version }),
    });
    if (selection !== state.selection) return;
    reportHookResults(res.hook_results);
    showBanner(
      sp.kind === "lesson" ? `${sp.code} 已保存进入「教训」` : `${sp.code} 已保存进入「开发中」`,
      "info"
    );
    state.collapsedGroups.in_progress = false;
    await refreshAfterWrite(sp.slug, res);
  } catch (err) {
    if (selection === state.selection) {
      showBanner(err.message, "error");
      if (err.status === 409) await refreshAfterWrite(sp.slug);
    }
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
        onForce: stageConfirmation(sp, executeSaveSpec),
      });
      return;
    }
    await executeSaveSpec(sp);
  } else if (action === "implement") {
    if (sp.status !== "saved") return;
    const phaseId = phasePlan(sp).current;
    if (!phaseId) return showBanner("没有可执行的阶段", "error");
    await dispatchPhaseToAgent(phaseId);
  } else if (action === "archive") {
    await archiveSelectedSpecWithGate();
  }
}

async function dispatchPhaseToAgent(phaseId, repeat = false, recoverSessionId = null) {
  const sp = state.selectedSpec;
  if (!sp || pendingDispatches.has(sp.slug)) return;
  const plan = phasePlan(sp);
  if ((plan.blocked && !needsHandoff(sp)) || plan.reason || plan.current !== phaseId) return;
  const wf = sp.workflow || {};
  const recover = needsHandoff(sp) && wf.wf === phaseId;
  if (!repeat && (recover || sp.prior_dispatch || (wf.wf === phaseId && wf.task === "exec"))) {
    openGateModal({
      title: recover ? "启动实施会话" : "重新执行 " + phaseId,
      subtitle: recover ? "请核对草稿记录，确认尚未开工且没有其他实施会话。" : "已有派发记录，请先核对终端，避免重复执行。",
      issues: [],
      forceLabel: recover ? "确认尚未开工，启动实施" : "确认重新执行",
      onForce: stageConfirmation(sp, fresh => dispatchPhaseToAgent(phaseId, true, recover ? fresh.session.session_id : null), recover),
    });
    return;
  }
  const selection = state.selection;
  pendingDispatches.set(sp.slug, phaseId);
  renderPhasesBar(sp);
  try {
    const res = await api(`/api/specs/${encodeURIComponent(sp.slug)}/dispatch-phase`, {
      method: "POST",
      body: JSON.stringify({
        phase: phaseId, version: wf.version, content: sp.content, repeat,
        recover_session_id: recoverSessionId, ...estimateTerminalDims(),
      }),
    });
    if (state.selection !== selection) return;
    const current = state.selectedSpec;
    if (!current || current.slug !== sp.slug || current.workflow?.version > res.workflow.version) return;
    for (const old of current.sessions || []) {
      if (old.mode === "create" && old.session_id !== res.session.session_id) old.draft_history = true;
    }
    upsertSpecSession(current, res.session);
    state.activeTabBySpec[sp.slug] = "main";
    if (res.session.claude_session_id) current.claude_session_id = res.session.claude_session_id;
    if (res.session.thread_id) current.codex_thread_id = res.session.thread_id;
    current.status = res.status;
    delete current.prior_dispatch;
    current.workflow = res.workflow;
    renderWorkspaceMetadataAndDoc(current, { preserveScroll: true });
    renderTerminalTabs();
    applyPaneVisibility({ showAgent: true, showDoc: state.showDoc });
    attachTerminal(res.session.session_id);
    showBanner(`已发送 ${phaseId}`, "info");
    reportHookResults(res.hook_results);
  } catch (err) {
    if (selection !== state.selection) return;
    if (!err.status || err.status >= 500 || err.message.includes("送达未知")) {
      showBanner(`请在主会话核实 ${phaseId} 是否已收到`, "warn");
    } else {
      showBanner(err.message, "error");
    }
  } finally {
    pendingDispatches.delete(sp.slug);
    if (state.selectedSpec?.slug === sp.slug) renderPhasesBar(state.selectedSpec);
    await loadSpecs({ syncSelected: true });
  }
}

export function wireWorkflow() {
  listen(document.getElementById("gate-modal"), "cancel", (event) => {
    event.preventDefault();
    closeGateModal();
  });
  listen(document.getElementById("btn-stage-action"), "click", handleStageAction);
  listen(document.getElementById("btn-close-gate"), "click", closeGateModal);
  listen(document.getElementById("btn-cancel-gate"), "click", closeGateModal);
  listen(document.getElementById("btn-force-gate"), "click", confirmForceGate);
  listen(document.querySelector("#gate-modal .modal-backdrop"), "click", closeGateModal);
}
