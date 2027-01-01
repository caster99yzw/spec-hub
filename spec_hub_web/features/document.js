import { state, listen } from "../core/state.js?v=54";
import { isAgentDisabledForSpec } from "./workspace.js?v=54";
import { renderPhasesBar } from "./workflow.js?v=54";
import { archiveLabel } from "./archive.js?v=54";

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

export function renderMarkdown(mdText, { preserveScroll = false, slug = null, diff = "" } = {}) {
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

export function renderWorkspaceMetadataAndDoc(sp, { preserveScroll = false } = {}) {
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
