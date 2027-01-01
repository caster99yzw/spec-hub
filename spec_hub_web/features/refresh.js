import { state, lifetime, listen } from "../core/state.js?v=63";
import { invalidateReads } from "../core/http.js?v=63";
import { scheduleFitTerminal, reconnectActiveTerminals } from "./terminal.js?v=63";
import { loadProjects } from "./projects.js?v=63";
import { loadSpecs } from "./specs.js?v=63";
import { refreshReviewerProfile } from "./reviewer.js?v=63";
import { loadIntakeOrders, isIntakePopoverOpen } from "./intake.js?v=63";

let timer;
let scheduled;
let foregroundPending = false;
let ticks = 0;

function reconcile(full) {
  if (document.hidden || lifetime.signal.aborted) return;
  if (full || isIntakePopoverOpen()) loadIntakeOrders();
  if (full) {
    ticks = 0;
    loadProjects({ background: true }).catch(() => {});
  }
  if (state.workspaceMode === "reviewer") {
    refreshReviewerProfile().catch(() => {});
  }
  loadSpecs({ syncSelected: true }).catch(() => {});
}

// Join a pending read in the same turn that marks it dirty. Waiting for
// projects first can miss the trailing list request and issue a third GET.
export function scheduleSync(full = false) {
  if (lifetime.signal.aborted || foregroundPending) return;
  if (full) {
    clearTimeout(scheduled);
    scheduled = null;
    foregroundPending = true;
    queueMicrotask(() => {
      foregroundPending = false;
      invalidateReads();
      reconcile(true);
    });
  } else if (!scheduled) {
    scheduled = setTimeout(() => {
      scheduled = null;
      invalidateReads();
      reconcile(false);
    }, 250);
  }
}

export function startRefresh() {
  function resume() {
    if (document.hidden) return;
    reconnectActiveTerminals();
    scheduleFitTerminal();
    scheduleSync(true);
  }
  listen(document, "visibilitychange", resume);
  listen(window, "focus", resume);
  listen(window, "online", resume);
  listen(window, "pageshow", event => { if (event.persisted) resume(); });
  timer = setInterval(() => {
    if (!document.hidden) reconcile(++ticks >= 3);
  }, 5000);
}

export function stopRefresh() {
  clearInterval(timer);
  clearTimeout(scheduled);
}
