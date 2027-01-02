import { api } from "../core/http.js?v=73";
import { scheduleSync } from "./refresh.js?v=73";

const labels = {pending:"待确认", later:"已暂缓", rejected:"已拒绝", active:"已生效", revoked:"已撤销"};
const stages = {spec:"起草与需求审查", coding:"实施、代码审查与归档", lesson:"经验提炼与审查"};

function add(parent, tag, text = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  parent.append(node);
  return node;
}

let generation = 0;

export async function openDecisions(historyView = false) {
  const request = ++generation;
  const dialog = document.getElementById("preference-decisions");
  const list = document.getElementById("suggestion-list");
  const status = dialog.querySelector("[role=status]");
  const batch = document.getElementById("accept-selected");
  const reload = document.getElementById("reload-decisions");
  const selected = new Map();
  if (!dialog.open) dialog.showModal();
  status.textContent = "正在读取…";
  batch.classList.add("hidden");
  list.replaceChildren();
  const pendingButton = document.getElementById("decisions-pending");
  const historyButton = document.getElementById("decisions-history");
  pendingButton.disabled = historyButton.disabled = true;
  reload.onclick = () => openDecisions(historyView);
  let snapshot;
  try {
    snapshot = await api("/api/reviewer/decisions");
    if (request !== generation || !dialog.open) return;
  } catch (error) {
    if (request === generation) status.textContent = error.message;
    return;
  }
  status.textContent = "";
  let busy = false;
  async function submit(decisions) {
    if (busy || request !== generation) return;
    busy = true;
    status.textContent = "正在保存…";
    try {
      await api("/api/reviewer/decisions", {method:"POST",
        body: JSON.stringify({version:snapshot.version, decisions})});
      scheduleSync();
      if (dialog.open && request === generation) await openDecisions(historyView);
    } catch (error) {
      if (request !== generation) return;
      status.textContent = error.status ? error.message : "送达未知，请重新核对后再决定。";
      busy = false;
    }
  }

  batch.onclick = () => submit([...selected.values()].map(read => read("accept")));
  const waiting = row => row.state === "pending" || row.state === "later";
  const pendingItems = snapshot.items.filter(waiting);
  const completed = snapshot.items.filter(row => !waiting(row));
  pendingButton.textContent = "待处理 · " + pendingItems.length;
  historyButton.textContent = "已处理 · " + completed.length;
  pendingButton.disabled = historyButton.disabled = false;
  const views = new Map();
  function show(history) {
    if (busy || request !== generation) return;
    historyView = history;
    for (const button of [pendingButton, historyButton]) {
      const current = (button === historyButton) === history;
      button.classList.toggle("active", current);
      button.setAttribute("aria-pressed", String(current));
    }
    const items = history ? completed : pendingItems;
    batch.classList.toggle("hidden", history || !selected.size);
    status.textContent = items.length ? "" : history ? "暂无已处理记录" : "没有待处理建议";
    // Keep unsaved edits and selections when checking previous decisions.
    if (!views.has(history)) {
      const container = document.createElement("div");
      for (const row of items) renderRow(container, row, items.length);
      views.set(history, container);
    }
    list.replaceChildren(views.get(history));
    dialog.scrollTop = 0;
  }
  pendingButton.onclick = () => show(false);
  historyButton.onclick = () => show(true);
  show(historyView);

  function renderRow(container, row, count) {
    const section = add(container, "section");
    const detail = add(section, "details");
    const pending = waiting(row);
    detail.open = pending || count === 1;
    add(detail, "summary", "#" + row.id + " · " + labels[row.state] + " · " + row.project + " · " + row.topic);
    add(detail, "p", row.project + " / " + row.source + " · " + row.evidence);
    add(detail, "p", "原判断 · " + row.previous);
    if (row.conflict) add(detail, "p", "取舍 · " + row.conflict);
    for (const item of row.related) {
      add(detail, "p", "已有 #" + item.id + " · " + (item.project || "全局") + " · " + item.rule + "（例外：" + item.exception + "）");
    }
    const area = add(detail, "p", stages[row.scope]);
    const editable = pending || row.state === "active";
    const rule = add(detail, "textarea");
    rule.setAttribute("aria-label", "采用后的判断");
    rule.value = row.rule;
    rule.readOnly = !editable;
    rule.maxLength = 500;
    const exception = add(add(detail, "label", "不适用的反例 "), "input");
    exception.type = "text";
    exception.setAttribute("aria-label", "不适用的反例");
    exception.value = row.exception;
    exception.readOnly = !editable;
    exception.maxLength = 500;
    const scope = add(detail, "select");
    scope.setAttribute("aria-label", "适用项目");
    scope.add(new Option("仅 " + row.project, "local"));
    scope.add(new Option("所有项目", "global"));
    scope.value = row.local ? "local" : "global";
    scope.disabled = !editable;
    const baseline = add(detail, "details");
    const update = () => {
      baseline.replaceChildren();
      add(baseline, "summary", "核对当前工程偏好原文");
      const source = scope.value === "global" ? "" : row.project;
      const prefs = (snapshot.assets[source] || []).filter(p => p.scopes.includes(row.scope));
      if (!prefs.length) add(baseline, "p", "当前范围未配置工程偏好");
      for (const pref of prefs) {
        const entry = add(baseline, "details");
        add(entry, "summary", pref.title + " · " + pref.origin);
        add(entry, "p", pref.body);
      }
      area.textContent = stages[row.scope] + (scope.value === "global"
        ? " · 所有项目将收到判断和反例，请移除私有信息" : " · 仅 " + row.project);
    };
    scope.onchange = update;
    update();
    if (row.history.length) {
      const history = add(detail, "details");
      add(history, "summary", "决定记录");
      for (const h of row.history) {
        const name = {accept:"采用",revise:"修订",later:"暂缓",reject:"拒绝",revoke:"撤销"}[h.action];
        add(history, "p", h.time + " · " + name + " · " + (h.project_only ? row.project : "所有项目") +
          " · " + h.prior + " → " + h.result);
        if (h.prior_exception !== h.exception) {
          add(history, "p", "反例 · " + h.prior_exception + " → " + h.exception);
        }
      }
    }
    if (!editable) return;
    const actions = add(detail, "div");
    actions.className = "actions";
    const decision = action => ({id:row.id, action, rule:rule.value, exception:exception.value, local:scope.value === "local"});
    const button = (name, action, primary = false) => {
      const btn = add(actions, "button", name);
      btn.className = "btn btn-sm " + (primary ? "btn-primary" : "btn-ghost");
      btn.onclick = () => submit([decision(action)]);
    };
    if (pending) {
      button("确认采用", "accept", true);
      button("拒绝", "reject");
      if (row.state === "pending") button("稍后处理", "later");
      if (!row.conflict && !row.related.length && count > 1) {
        const label = add(actions, "label", "批量采用");
        const box = add(label, "input");
        box.type = "checkbox";
        box.onchange = () => {
          if (box.checked) selected.set(row.id, decision);
          else selected.delete(row.id);
          batch.classList.toggle("hidden", historyView || !selected.size);
          batch.textContent = "确认采用选中 " + selected.size + " 项";
        };
        detail.ontoggle = () => {
          if (!detail.open && box.checked) box.click();
        };
      }
    } else {
      button("确认修订", "revise", true);
      button("撤销采用", "revoke");
    }
  }
}
