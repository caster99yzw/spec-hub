import { showBanner } from "../core/ui.js?v=62";
import { listen } from "../core/state.js?v=62";
import { refreshTerminalThemes } from "./terminal.js?v=62";
import { api } from "../core/http.js?v=62";

/* Session defaults and model selection. Persist settings on the server, not in web storage. */
export const agentUI = (() => {
  const byId = id => document.getElementById(id);
  const roles = {main:"Spec 主会话", lesson:"Lesson 提炼", verify:"Verify 验证", archive:"Archive 归档",
    chat:"Chat 聊天", reviewer:"Reviewer 人设", enhance:"语义增强"};
  const dialog = byId("agent-settings");
  const claudeModels = ["sonnet", "opus", "haiku"].map(model => ({model, name:model}));
  const submit = dialog.querySelector('[type="submit"]');
  const refreshButton = byId("agent-refresh");
  const status = byId("agent-status");
  let current, pendingCreate, creation = 0;

  function selector(form, label, value, temporary = false) {
    const {info, rows} = form;
    const row = document.createElement("div");
    row.className = "agent-row";
    const title = document.createElement("span");
    title.textContent = label;
    const agent = document.createElement("select");
    const modelField = document.createElement("div");
    modelField.className = "agent-model";
    const picker = document.createElement("select");
    const model = document.createElement("input");
    modelField.append(picker, model);
    const effort = document.createElement("select");
    for (const [el, name] of [[agent,"Agent"],[picker,"模型"],[model,"自定义模型"],[effort,"Effort"]]) {
      el.className = "field";
      el.setAttribute("aria-label", label + " " + name);
    }
    const inherit = !temporary && label !== "全局默认";
    if (inherit) agent.add(new Option("继承", ""));
    for (const [key, name] of [["codex","Codex"],["claude","Claude Code"]]) {
      agent.add(new Option(name + (info.installed[key] ? "" : " · 未检测到"), key));
    }
    agent.value = value.agent || "";
    model.value = value.model || "";
    model.maxLength = 160;
    model.autocomplete = "off";
    model.placeholder = "输入模型 ID";
    model.pattern = "[a-zA-Z0-9_][a-zA-Z0-9_.\\/:@+\\-]*";
    let last = agent.value;
    let editingCustom = false;
    function populateModels(preserveDraft = false) {
      if (!preserveDraft) editingCustom = false;
      const current = agent.value || rows[0].agent.value;
      const choices = current === "codex" ? form.catalog : claudeModels;
      const group = document.createElement("optgroup");
      group.label = current === "codex" ? "Codex" : "Claude Code";
      for (const item of choices) group.append(new Option(item.name || item.model, item.model));
      const fallback = inherit && !agent.value ? "继承" : "跟随 CLI";
      picker.replaceChildren(new Option(fallback, ""), group, new Option("自定义模型…", "@custom"));
      picker.value = editingCustom || (model.value && !choices.some(m => m.model === model.value))
        ? "@custom" : model.value;
      model.hidden = picker.value !== "@custom";
    }
    function refresh(selected = effort.value) {
      const current = agent.value || rows[0].agent.value;
      const chosenModel = model.value.trim() || (inherit && !agent.value ? rows[0].model.value.trim() : "");
      const match = current === "codex" && form.catalog.find(m => m.model === chosenModel);
      const levels = match ? match.efforts : info.efforts[current];
      effort.replaceChildren(new Option(inherit && !agent.value && !model.value.trim() ? "继承" : "默认", ""));
      for (const level of levels) effort.add(new Option(level, level));
      if (selected && !levels.includes(selected) && !match) effort.add(new Option(selected, selected));
      effort.value = levels.includes(selected) || !match ? selected || "" : "";
    }
    populateModels();
    refresh(value.effort);
    const read = () => {
      const profile = {agent:agent.value, model:model.value.trim() || null, effort:effort.value || null};
      if (!profile.agent) {
        delete profile.agent;
        if (!profile.model) delete profile.model;
        if (!profile.effort && !profile.model) delete profile.effort;
      }
      return profile;
    };
    agent.onchange = () => {
      if (!inherit && !temporary) info.settings.presets[last] = {...read(), agent:last};
      last = agent.value;
      const preset = info.settings.presets[last] || {};
      model.value = preset.model || "";
      populateModels();
      refresh(preset.effort);
      if (!inherit && !temporary) {
        for (const child of rows.slice(1)) {
          if (!child.agent.value) {
            child.model.value = "";
            child.populateModels();
            child.refresh("");
          }
        }
      }
    };
    model.oninput = () => {
      editingCustom = picker.value === "@custom";
      refresh();
      if (!inherit && !temporary) rows.slice(1).forEach(child => child.refresh());
    };
    picker.onchange = () => {
      model.hidden = picker.value !== "@custom";
      model.value = model.hidden ? picker.value : "";
      model.oninput();
      if (!model.hidden) model.focus();
    };
    row.append(title, agent, modelField, effort);
    return {agent, row, read, model, refresh, populateModels};
  }

  function active(form) {
    return current === form && dialog.open;
  }

  async function discover(form) {
    const request = ++form.request;
    const valid = () => request === form.request && (form.temporary
      ? form.temporary === creation : active(form));
    if (!form.info.installed.codex) {
      if (!form.temporary) status.textContent = "未检测到 Codex CLI";
      return;
    }
    if (!form.temporary) status.textContent = "正在读取 Codex 模型…";
    try {
      const models = await api("/api/agents/codex/models");
      if (!valid()) return;
      form.catalog = models;
      if (!form.temporary) status.textContent = models.length + " 个 Codex 模型";
      for (const row of form.rows) {
        row.populateModels(true);
        row.refresh();
      }
    } catch {
      if (valid() && !form.temporary) status.textContent = "模型列表不可用，可手动输入。";
    }
  }

  async function open() {
    const form = current = {rows: [], catalog: [], request: 0};
    submit.disabled = refreshButton.disabled = true;
    byId("agent-default").replaceChildren();
    byId("agent-overrides").replaceChildren();
    dialog.querySelector("details").open = false;
    status.textContent = "正在加载 Agent 设置…";
    const selected = document.documentElement.dataset.appearance;
    byId("appearance").querySelector('[value="' + selected + '"]').checked = true;
    dialog.showModal();
    try {
      // Each opening needs a fresh read, even when a previous GET is pending.
      form.info = await api("/api/agents");
      if (!active(form)) return;
      const {settings} = form.info;
      form.rows.push(selector(form, "全局默认", settings.default));
      for (const [key, label] of Object.entries(roles)) {
        form.rows.push(selector(form, label, settings.overrides[key] || {}));
      }
      byId("agent-default").replaceChildren(form.rows[0].row);
      byId("agent-overrides").replaceChildren(...form.rows.slice(1).map(r => r.row));
      submit.disabled = refreshButton.disabled = false;
      discover(form);
    } catch (err) {
      if (active(form)) status.textContent = "Agent 设置加载失败：" + err.message;
    }
  }

  async function save(e) {
    e.preventDefault();
    const form = current;
    if (!active(form) || submit.disabled) return;
    const {rows, info} = form;
    const settings = info.settings;
    settings.default = rows[0].read();
    settings.presets[settings.default.agent] = settings.default;
    settings.overrides = {};
    Object.keys(roles).forEach((key, index) => {
      const profile = rows[index+1].read();
      if (Object.keys(profile).length) settings.overrides[key] = profile;
    });
    submit.disabled = refreshButton.disabled = true;
    form.request++;
    try {
      await api("/api/agents", {method:"PUT", body:JSON.stringify(settings)});
      if (!active(form)) return;
      dialog.close();
      showBanner("Agent 设置已保存，仅影响新会话", "info");
    } catch (err) {
      if (!active(form)) return;
      submit.disabled = refreshButton.disabled = false;
      status.textContent = err.message;
    }
  }

  function wire() {
    listen(byId("btn-agent-settings"), "click", open);
    listen(dialog, "close", () => {
      if (dialog.open) return;
      current = null;
      byId("btn-agent-settings").focus();
    });
    listen(byId("appearance"), "change", event => {
      const value = event.target.value;
      if (value !== "light" && value !== "dark") return;
      document.documentElement.dataset.appearance = value;
      refreshTerminalThemes();
      try { localStorage.setItem("spechub.appearance", value); } catch { /* Page only. */ }
    });
    listen(refreshButton, "click", () => discover(current));
    listen(byId("agent-form"), "submit", save);
  }

  async function createOptions() {
    const panel = byId("create-agent");
    const id = ++creation;
    pendingCreate = null;
    panel.replaceChildren();
    try {
      const info = await api("/api/agents");
      if (id !== creation) return;
      const form = {info, rows: [], catalog: [], request: 0, temporary: id};
      const {default:base, overrides, presets} = info.settings;
      const main = overrides.main || {};
      const profile = main.agent && main.agent !== base.agent ? presets[main.agent] : base;
      pendingCreate = selector(form, "本次会话", {...profile, ...main}, true);
      panel.replaceChildren(pendingCreate.row);
      form.rows.push(pendingCreate);
      discover(form);
    } catch (err) { if (id === creation) showBanner(err.message, "warn"); }
  }

  return {wire, createOptions, createProfile: () => pendingCreate?.read()};
})();
