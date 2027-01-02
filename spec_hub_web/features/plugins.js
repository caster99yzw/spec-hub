import { listen } from "../core/state.js?v=76";
import { escapeHtml, showBanner } from "../core/ui.js?v=76";
import { api } from "../core/http.js?v=76";
import { openGateModal } from "./workflow.js?v=76";

async function openPluginsModal() {
  document.getElementById("plugins-modal").classList.remove("hidden");
  await loadAndRenderPlugins();
}

export function closePluginsModal() {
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
    delBtn.addEventListener("click", () => {
      openGateModal({
        title: "卸载插件",
        subtitle: `确定卸载插件「${p.name}」？`,
        issues: [],
        forceLabel: "卸载",
        onForce: async () => {
          try {
            await api(`/api/plugins/${encodeURIComponent(p.name)}`, { method: "DELETE" });
            await loadAndRenderPlugins();
          } catch (err) {
            showBanner(err.message, "error");
          }
        },
      });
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

export function wirePlugins() {
  listen(document.getElementById("btn-manage-plugins"), "click", openPluginsModal);
  listen(document.getElementById("btn-close-plugins"), "click", closePluginsModal);
  listen(document.getElementById("btn-install-plugin"), "click", handleInstallPlugin);
  listen(document.querySelector("#plugins-modal .modal-backdrop"), "click", closePluginsModal);
}
