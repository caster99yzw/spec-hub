import { state, lifetime, listen } from "./core/state.js?v=72";
import { showBanner } from "./core/ui.js?v=72";
import { disposeTerminals } from "./features/terminal.js?v=72";
import { selectSpec, loadAppMeta, wireWorkspace } from "./features/workspace.js?v=72";
import { loadProjects, closeProjectPicker, closeProjectsModal, wireProjects } from "./features/projects.js?v=72";
import { closePluginsModal, wirePlugins } from "./features/plugins.js?v=72";
import {
  loadSpecs,
  openCreateModal,
  closeCreateModal,
  openPalette,
  closePalette,
  wireSpecs,
} from "./features/specs.js?v=72";
import { wireDocument } from "./features/document.js?v=72";
import { closeGateModal, wireWorkflow } from "./features/workflow.js?v=72";
import { wireArchive } from "./features/archive.js?v=72";
import { wireTabs } from "./features/tabs.js?v=72";
import { closeVerifyModal, wireVerify } from "./features/verify.js?v=72";
import { wireReviewer } from "./features/reviewer.js?v=72";
import { loadIntakeOrders, closeIntakePopover, wireIntake } from "./features/intake.js?v=72";
import { startRefresh, stopRefresh } from "./features/refresh.js?v=72";

async function boot() {
  wireProjects();
  wireSpecs();
  wireReviewer();
  wirePlugins();
  wireTabs();
  wireVerify();
  wireWorkspace();
  wireWorkflow();
  wireArchive();
  wireDocument();
  wireIntake();
  listen(window, "keydown", (e) => {
    if (document.getElementById("agent-settings").open) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      openPalette();
    } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "n") {
      e.preventDefault();
      openCreateModal();
    } else if (e.key === "Escape") {
      closeProjectPicker();
      closePluginsModal();
      closeProjectsModal();
      closeIntakePopover();
      closePalette();
      closeCreateModal();
      closeVerifyModal();
      closeGateModal();
    } else if ((e.key === "ArrowUp" || e.key === "ArrowDown") && !e.ctrlKey && !e.metaKey && !e.altKey) {
      // Allow Up/Down arrow navigation across visible sidebar spec cards unless
      // focus is inside an input/textarea/select, xterm terminal, or an open modal/picker.
      const active = document.activeElement;
      const inInput =
        active &&
        (active.tagName === "INPUT" ||
          active.tagName === "TEXTAREA" ||
          active.tagName === "SELECT" ||
          active.isContentEditable ||
          (active.closest && active.closest(".xterm")));
      const modalOpen = !!document.querySelector(".modal:not(.hidden)");
      const pickerOpen = !document.getElementById("project-picker-menu").classList.contains("hidden");
      if (inInput || modalOpen || pickerOpen) return;

      const cards = Array.from(document.querySelectorAll("#spec-groups .spec-card"));
      if (cards.length === 0) return;
      e.preventDefault();
      const idx = cards.findIndex((c) => c.dataset.slug === state.selectedSlug);
      const delta = e.key === "ArrowDown" ? 1 : -1;
      const nextIdx =
        idx < 0
          ? delta > 0
            ? 0
            : cards.length - 1
          : Math.max(0, Math.min(cards.length - 1, idx + delta));
      if (nextIdx === idx) return;
      const targetSlug = cards[nextIdx].dataset.slug;
      if (!targetSlug) return;
      selectSpec(targetSlug).then(() => {
        const el = document.querySelector(
          `#spec-groups .spec-card[data-slug="${CSS.escape(targetSlug)}"]`
        );
        if (el) el.scrollIntoView({ block: "nearest" });
      });
    }
  });
  listen(window, "beforeunload", (e) => {
    // In browser mode (`spechub ui`), warn before closing when in-progress specs or distilling lessons exist.
    // Desktop mode (`pywebview`) uses native `window.events.closing` dialog instead.
    if (window.pywebview) return;
    const hasActive = (state.specs || []).some(
      (s) =>
        (s.kind !== "lesson" && s.status === "in_progress") ||
        (s.kind === "lesson" && (s.status === "draft" || s.status === "in_progress"))
    );
    if (hasActive) {
      e.preventDefault();
      e.returnValue = "";
    }
  });
  listen(window, "pagehide", event => {
    if (event.persisted) return;
    lifetime.abort();
    stopRefresh();
    disposeTerminals();
  });
  try {
    await loadAppMeta();
    await loadProjects();
    await loadSpecs();
    await loadIntakeOrders();
  } finally {
    // A failed initial read must not disable online and foreground recovery.
    if (!lifetime.signal.aborted) startRefresh();
  }
}

boot().catch(error => showBanner(error.message, "error"));
