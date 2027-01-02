import { listen } from "../core/state.js?v=76";
import { showBanner } from "../core/ui.js?v=76";
import { api, readLatest } from "../core/http.js?v=76";
import { selectSpec } from "./workspace.js?v=76";
import { loadSpecs } from "./specs.js?v=76";
import { openGateModal } from "./workflow.js?v=76";

const intake = {
  orders: [],
  daemon: { enabled: false },
};

export function isIntakePopoverOpen() {
  const pop = document.getElementById("intake-popover");
  return !!pop && !pop.classList.contains("hidden");
}

function updateIntakeIndicator() {
  const dot = document.getElementById("intake-pool-dot");
  if (!dot) return;
  const pendingCount = (intake.orders || []).filter(
    (o) => o.status === "queued" || o.status === "error"
  ).length;
  dot.classList.toggle("hidden", pendingCount === 0);
  dot.textContent = pendingCount > 99 ? "99+" : String(pendingCount);
  dot.parentElement.setAttribute("aria-label", pendingCount ? `接单池，${pendingCount} 项待处理` : "接单池");
}

function renderIntakePopover() {
  const daemon = intake.daemon || { enabled: false };
  document.getElementById("intake-daemon-state").textContent = daemon.enabled ? "自动接单中" : "自动接单已停";
  const dot = document.getElementById("intake-daemon-dot");
  const toggleBtn = document.getElementById("btn-intake-toggle-daemon");
  if (dot) {
    dot.className = "status-dot " + (daemon.enabled ? "dot-running" : "dot-none");
    dot.title = daemon.enabled ? "Daemon 运行中" : "Daemon 已停止";
  }
  if (toggleBtn) {
    toggleBtn.textContent = daemon.enabled ? "停止" : "启动";
    toggleBtn.classList.toggle("btn-primary", !daemon.enabled);
    toggleBtn.classList.toggle("btn-ghost", !!daemon.enabled);
  }

  const STATUS_LABELS = {
    queued: "待接单",
    claimed: "已接单",
    done: "已完成",
    error: "异常",
  };

  const orders = (intake.orders || []).filter((o) => o.status !== "dismissed");
  const listEl = document.getElementById("intake-order-list");
  if (!listEl) return;
  if (orders.length === 0) {
    listEl.innerHTML = '<div class="muted" style="padding:8px 6px;">暂无单据</div>';
    return;
  }

  // Keep the dialog's return-focus target connected across background polls.
  const previous = new Map(Array.from(listEl.children, el => [el.dataset.orderId, el]));
  for (const [index, o] of orders.entries()) {
    const row = document.createElement("div");
    const clickable = !!o.spec_slug;
    row.className = "intake-row" + (clickable ? " clickable" : "");
    row.dataset.orderId = String(o.id);
    row.dataset.status = o.status;
    if (o.spec_slug) row.dataset.specSlug = o.spec_slug;
    row.title = [o.title, o.project_name, o.reason].filter(Boolean).join("\n");

    const main = document.createElement("div");
    main.className = "intake-row-main";
    const title = document.createElement("div");
    title.className = "intake-row-title";
    title.textContent = o.title || `(${o.external_id})`;
    const meta = document.createElement("div");
    meta.className = "intake-row-meta";
    meta.textContent = o.project_name || "未指定项目";
    main.appendChild(title);
    main.appendChild(meta);

    const right = document.createElement("div");
    right.className = "intake-row-right";
    const badge = document.createElement("span");
    badge.className = `intake-row-status ${o.status}`;
    badge.textContent = STATUS_LABELS[o.status] || o.status;
    right.appendChild(badge);

    if (o.status === "queued" || o.status === "error") {
      const dismissBtn = document.createElement("button");
      dismissBtn.type = "button";
      dismissBtn.className = "intake-dismiss-btn";
      dismissBtn.title = "忽略";
      dismissBtn.textContent = "忽略";
      dismissBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        openGateModal({
          title: "忽略此单据？",
          subtitle: `「${title.textContent}」将从接单池移除，不再自动接单。`,
          forceLabel: "确认忽略",
          onForce: async () => {
            try {
              await api(`/api/intake/orders/${o.id}/dismiss`, { method: "POST", body: "{}" });
              await loadIntakeOrders();
            } catch (err) {
              showBanner(`忽略失败: ${err.message}`, "error");
            }
          },
        });
      });
      right.appendChild(dismissBtn);
    }

    row.appendChild(main);
    row.appendChild(right);

    if (clickable) {
      row.tabIndex = 0;
      row.setAttribute("role", "button");
      row.addEventListener("keydown", e => {
        if (e.target === row && (e.key === "Enter" || e.key === " ")) {
          e.preventDefault();
          row.click();
        }
      });
      row.addEventListener("click", async () => {
        closeIntakePopover();
        await Promise.all([selectSpec(o.spec_slug), loadSpecs()]);
      });
    }
    const existing = previous.get(row.dataset.orderId);
    const next = existing?.isEqualNode(row) ? existing : row;
    const current = listEl.children[index];
    if (current !== next) listEl.insertBefore(next, current || null);
    if (existing && existing !== next) existing.remove();
    previous.delete(row.dataset.orderId);
  }
  for (const stale of previous.values()) stale.remove();
}

export async function loadIntakeOrders() {
  try {
    const res = await readLatest("/api/intake/orders");
    intake.orders = (res && Array.isArray(res.orders)) ? res.orders : [];
    intake.daemon = (res && res.daemon) ? res.daemon : { enabled: false };
    updateIntakeIndicator();
    if (isIntakePopoverOpen()) {
      renderIntakePopover();
    }
  } catch (_) {
    // Non-fatal during background poll
  }
}

async function toggleIntakePopover(e) {
  if (e) e.stopPropagation();
  if (isIntakePopoverOpen()) {
    closeIntakePopover();
    return;
  }
  const pop = document.getElementById("intake-popover");
  const btn = document.getElementById("btn-intake-pool");
  if (!pop) return;
  pop.classList.remove("hidden");
  if (btn) {
    btn.classList.add("active");
    btn.setAttribute("aria-expanded", "true");
  }
  await loadIntakeOrders();
}

export function closeIntakePopover() {
  const pop = document.getElementById("intake-popover");
  const btn = document.getElementById("btn-intake-pool");
  if (pop) pop.classList.add("hidden");
  if (btn) {
    btn.classList.remove("active");
    btn.setAttribute("aria-expanded", "false");
  }
}

async function toggleIntakeDaemon() {
  const cur = !!(intake.daemon && intake.daemon.enabled);
  const btn = document.getElementById("btn-intake-toggle-daemon");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/intake/daemon", {
      method: "POST",
      body: JSON.stringify({ enabled: !cur }),
    });
    if (res && res.daemon) intake.daemon = res.daemon;
    await loadIntakeOrders();
  } catch (err) {
    showBanner(`切换 Daemon 失败: ${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

export function wireIntake() {
  const intakePoolBtn = document.getElementById("btn-intake-pool");
  if (intakePoolBtn) listen(intakePoolBtn, "click", toggleIntakePopover);
  const toggleDaemonBtn = document.getElementById("btn-intake-toggle-daemon");
  if (toggleDaemonBtn) listen(toggleDaemonBtn, "click", toggleIntakeDaemon);
  listen(document, "click", (e) => {
    if (!isIntakePopoverOpen()) return;
    const wrap = document.getElementById("intake-popover-wrap");
    if (wrap && !wrap.contains(e.target) && !e.target.closest("#gate-modal")) {
      closeIntakePopover();
    }
  });
}
