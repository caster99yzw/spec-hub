import { state, listen } from "../core/state.js?v=76";
import { isAgentDisabledForSpec } from "./workspace.js?v=76";
import { renderPhasesBar } from "./workflow.js?v=76";
import { archiveLabel } from "./archive.js?v=76";

let lastRenderedDocSlug = null;
let lastRenderedDocContent = null;
let lastRenderedDocDiff = null;

// Trust line numbers only when both sides of every unified hunk balance.
function parseDiff(lines) {
  let oldLine = 1, newLine = 1, oldEnd = 1, newEnd = 1;
  let inHunk = false, added = 0, removed = 0;
  const rows = [];
  for (const line of lines) {
    const header = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$/.exec(line);
    if (header) {
      if (oldLine !== oldEnd || newLine !== newEnd) return null;
      const oldCount = Number(header[2] ?? 1), newCount = Number(header[4] ?? 1);
      if (!oldCount && !newCount) return null;
      // Empty ranges point to the preceding line. Both sides skip the same unchanged lines.
      oldLine = Number(header[1]) + (oldCount ? 0 : 1);
      newLine = Number(header[3]) + (newCount ? 0 : 1);
      if (oldLine < oldEnd || oldLine - oldEnd !== newLine - newEnd) return null;
      oldEnd = oldLine + oldCount;
      newEnd = newLine + newCount;
      if (![oldEnd, newEnd].every(Number.isSafeInteger)) return null;
      inHunk = true;
      rows.push({kind: "hunk"});
    } else if (!inHunk) {
      if (!/^(diff --git |index |--- |\+\+\+ |(?:new file|deleted file|old|new) mode )/.test(line)) return null;
      rows.push({kind: "meta"});
    } else if (line === "\\ No newline at end of file") {
      rows.push({kind: "meta"});
    } else {
      const prefix = line[0];
      if (!["+", "-", " "].includes(prefix)) return null;
      const number = prefix === "-" ? oldLine : newLine;
      if (prefix !== "+") oldLine++;
      if (prefix !== "-") newLine++;
      if (oldLine > oldEnd || newLine > newEnd) return null;
      if (prefix === "+") added++;
      if (prefix === "-") removed++;
      rows.push({kind: prefix === "+" ? "add" : prefix === "-" ? "del" : "context", number});
    }
  }
  if (!inHunk || oldLine !== oldEnd || newLine !== newEnd) return null;
  return {rows, added, removed};
}

function renderDocDiff(text) {
  const view = document.getElementById("doc-diff");
  const button = document.getElementById("btn-doc-diff");
  button.textContent = "修改";
  view.replaceChildren();
  if (!text) return;
  const lines = text.replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n");
  const diff = parseDiff(lines);
  if (!diff) {
    view.textContent = text;
    return;
  }
  for (const [kind, count] of [["add", "+" + diff.added], ["del", "−" + diff.removed]]) {
    const stat = document.createElement("span");
    stat.className = kind;
    stat.textContent = count;
    button.append(stat);
  }
  const frag = document.createDocumentFragment();
  diff.rows.forEach(({kind, number}, index) => {
    const row = document.createElement("div");
    row.className = "doc-diff-line " + kind;
    if (number != null) row.dataset.line = number;
    row.textContent = lines[index];
    frag.append(row);
  });
  view.append(frag);
}

export function renderMarkdown(mdText, { preserveScroll = false, slug = null, diff = "" } = {}) {
  const renderedEl = document.getElementById("doc-rendered");
  const rawEl = document.getElementById("doc-raw");
  const diffEl = document.getElementById("doc-diff");
  const text = mdText || "";
  const diffText = diff?.trim() ? diff : "";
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

export function renderWorkspaceMetadataAndDoc(sp, { preserveScroll = false } = {}) {
  document.getElementById("ws-code").textContent = sp.code;
  for (const [id, value] of [["ws-project", sp.project], ["ws-title", sp.title]]) {
    const label = document.getElementById(id);
    label.title = label.textContent = value || "";
  }
  const openDir = document.getElementById("btn-open-dir");
  openDir.classList.remove("hidden");
  openDir.title = `打开项目目录：${sp.project_root_path}`;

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
  } else if (sp.status === "archived" && sp.ext_data?.release?.local) {
    stageBtn.textContent = stageBtn.disabled ? archiveLabel(sp) : "接续发布";
    stageBtn.className = "btn btn-outline";
    stageBtn.dataset.action = "archive";
    quickArchiveBtn.classList.add("hidden");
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
    a.textContent = (lnk.label || lnk.url) + " ↗";
    a.title = lnk.url;
    linksEl.appendChild(a);
  }

  renderMarkdown(sp.content || "", { preserveScroll, slug: sp.slug, diff: sp.diff || "" });
  renderPhasesBar(sp);

  const hideAgentActions = isAgentDisabledForSpec(sp);
  const agentToggleBtn = document.getElementById("btn-toggle-agent");
  if (agentToggleBtn) agentToggleBtn.classList.toggle("hidden", hideAgentActions);
}

export function wireDocument() {
  listen(document.getElementById("btn-doc-rendered"), "click", () => {
    state.docMode = "rendered";
    applyDocMode();
  });

  listen(document.getElementById("btn-doc-raw"), "click", () => {
    state.docMode = "raw";
    applyDocMode();
  });

  const docDiffBtn = document.getElementById("btn-doc-diff");
  if (docDiffBtn) {
    listen(docDiffBtn, "click", () => {
      state.docMode = "diff";
      applyDocMode();
    });
  }
}
