import { state, getSpecSessions } from "../core/state.js?v=63";
import { showBanner } from "../core/ui.js?v=63";
import { api } from "../core/http.js?v=63";
import { disposeTerminal } from "./terminal.js?v=63";
import { selectSpec, renderWorkspace } from "./workspace.js?v=63";
import { loadSpecs } from "./specs.js?v=63";

export async function executeDiscardLesson(sp) {
  try {
    const sidsToClose = new Set(getSpecSessions(sp).map((s) => s.session_id).filter(Boolean));
    for (const sid of sidsToClose) {
      await api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" }).catch(() => {});
      disposeTerminal(sid);
    }
    delete state.activeTabBySpec[sp.slug];
    await api(`/api/specs/${encodeURIComponent(sp.slug)}`, { method: "DELETE" });
    if (state.selectedSlug !== sp.slug) return loadSpecs();
    const selection = ++state.selection;
    state.selectedSlug = null;
    state.selectedSpec = null;
    showBanner(`${sp.code} 已丢弃并删除`, "info");
    await loadSpecs();
    if (selection !== state.selection) return;
    if (state.specs.length > 0) {
      await selectSpec(state.specs[0].slug);
    } else {
      renderWorkspace();
    }
  } catch (err) {
    showBanner(err.message, "error");
  }
}
