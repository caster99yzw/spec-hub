import { state, getSpecSessions, listen } from "../core/state.js?v=76";
import { showBanner, reportHookResults } from "../core/ui.js?v=76";
import { api } from "../core/http.js?v=76";
import { disposeTerminal } from "./terminal.js?v=76";
import { loadSpecs, refreshAfterWrite } from "./specs.js?v=76";
import { openGateModal, closeGateModal, stageConfirmation } from "./workflow.js?v=76";
import { executeDiscardLesson } from "./lessons.js?v=76";

export function checkArchiveGate(sp) {
  const issues = (sp.workflow?.checks || []).filter(c =>
    c.required && !c.waived && ["未验证", "失败"].includes(c.status)).map(c => [c.phase, c.name, c.status].join(" · "));
  if (sp.workflow?.wf?.startsWith("P") && sp.workflow.task !== "passed") {
    issues.push(sp.workflow.wf + " 尚未通过阶段审查");
  }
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

async function executeArchiveSpec(sp, { excludeFromSearch = false, force = false, target = null } = {}) {
  const selection = state.selection;
  try {
    const res = await api(`/api/specs/${encodeURIComponent(sp.slug)}/archive`, {
      method: "POST",
      body: JSON.stringify({ exclude_from_search: excludeFromSearch, force, target, content: sp.content, version: sp.workflow.version }),
    });
    if (selection === state.selection) reportHookResults(res.hook_results);
    const sidsToClose = new Set(getSpecSessions(sp).map((s) => s.session_id).filter(Boolean));
    for (const sid of sidsToClose) {
      await api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" }).catch(() => {});
      disposeTerminal(sid);
    }
    delete state.activeTabBySpec[sp.slug];
    if (selection !== state.selection) return loadSpecs();
    showBanner(
      excludeFromSearch ? `${sp.code} 已强制归档（不纳入检索）` : `${sp.code} 已归档`,
      "info"
    );
    await refreshAfterWrite(sp.slug);
  } catch (err) {
    if (selection === state.selection) showBanner(err.message, "error");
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
    issues: isLesson ? [] : [...checkArchiveGate(sp), "仅归档，不提交或推送。"],
    forceLabel: isLesson ? "确认丢弃" : "强制归档",
    onForce: stageConfirmation(sp, fresh => isLesson
      ? executeDiscardLesson(fresh)
      : executeArchiveSpec(fresh, { excludeFromSearch: true })),
  });
}

export function archiveLabel(sp) {
  return { reviewing: "审查中", publishing: "发布中", paused: "等待处理" }[sp.archive_job?.state];
}

async function startPublication(sp, target, policy) {
  const selection = state.selection;
  try {
    const job = await api(`/api/specs/${encodeURIComponent(sp.slug)}/publication`, {
      method: "POST", body: JSON.stringify({target, policy}),
    });
    if (selection !== state.selection) return loadSpecs();
    if (job.session_id) state.activeTabBySpec[sp.slug] = job.session_id;
    await refreshAfterWrite(sp.slug);
  } catch (err) {
    if (selection === state.selection) showBanner(err.message, "error");
    await loadSpecs({syncSelected:true});
  }
}

export async function archiveSelectedSpecWithGate() {
  if (!state.selectedSpec) return;
  const sp = state.selectedSpec;
  const followup = sp.status === "archived";
  const issues = followup ? [] : checkArchiveGate(sp);
  if (issues.length > 0) {
    openGateModal({
      title: "归档门禁未通过",
      subtitle: `${sp.code}「${sp.title}」存在未满足项，确认是否强制归档？`,
      issues: [...issues, "强制归档不提交或推送，缺口将保留。"],
      forceLabel: "强制归档",
      onForce: stageConfirmation(sp, fresh => executeArchiveSpec(fresh, {force: true}), false, true),
    });
    return;
  }
  const selection = state.selection;
  let preview;
  try {
    preview = await api(`/api/specs/${encodeURIComponent(sp.slug)}/publication?include_local=true`);
  } catch (err) {
    if (state.selection !== selection || state.selectedSlug !== sp.slug) return;
    showBanner(err.message, "warn");
    await loadSpecs({syncSelected:true});
    return;
  }
  if (state.selection !== selection || state.selectedSlug !== sp.slug) return;
  const {target} = preview;
  const results = (sp.workflow.checks || []).map(c =>
    [c.phase, c.waived ? "已调整范围" : c.required ? "必验" : "可选", c.name, c.status, c.evidence].join(" · "));
  if (!target && (followup || sp.archive_job?.commit)) {
    showBanner("已有审核提交，请恢复原仓库、分支和远端后继续归档。", "warn");
    return;
  }
  if (!target) {
    openGateModal({
      title: "仅归档", subtitle: [sp.project, sp.project_root_path, preview.local_reason, "不提交或推送"].join(" · "),
      issues: results, forceLabel: "仅归档", forceVariant: "primary",
      onForce: stageConfirmation(sp, fresh => executeArchiveSpec(fresh)),
    });
    return;
  }
  const policy = document.getElementById("archive-policy");
  const publish = stageConfirmation(sp, (fresh, value) => startPublication(fresh, target, value));
  const archiveOnly = stageConfirmation(sp, fresh => executeArchiveSpec(fresh, {target}));
  openGateModal({
    title: followup ? "接续发布 " + sp.ext_data.release.commit.slice(0, 12) : sp.archive_job ? "继续归档" : "归档 " + sp.code,
    subtitle: [sp.project, target.repository, sp.archive_job?.target?.branch || target.branch, target.remote].join(" · "),
    issues: [sp.archive_job?.error, ...results].filter(Boolean),
    forceLabel: followup ? "确认发布" : sp.archive_job ? "继续并归档" : "发布并归档",
    forceVariant: "primary",
    onForce: () => publish(policy.value),
  });
  document.querySelector("#gate-modal .modal-body").classList.remove("hidden");
  policy.querySelector('[value="local"]').disabled = followup;
  policy.value = followup ? "push" : sp.archive_job?.policy || preview.policy;
  policy.disabled = !!sp.archive_job?.remote_verified;
  policy.onchange = () => {
    document.getElementById("btn-force-gate").textContent =
      followup ? "确认发布" : policy.value === "local" ? "提交并归档" : "发布并归档";
  };
  if (!sp.archive_job || policy.value === "local") policy.onchange();
  policy.classList.remove("hidden");
  if (followup || sp.archive_job?.commit) return;
  const only = document.getElementById("btn-archive-only");
  only.classList.remove("hidden");
  only.onclick = () => { closeGateModal(); archiveOnly(); };
}

export function wireArchive() {
  listen(document.getElementById("btn-quick-archive"), "click", forceArchiveSelectedSpec);
}
