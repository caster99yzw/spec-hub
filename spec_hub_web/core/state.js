export const state = {
  projects: [],
  selectedProject: "",
  specs: [],
  selectedSlug: null,
  selectedSpec: null,
  selectedPhaseId: null,
  showAgent: false,
  showDoc: true,
  docMode: "rendered",
  collapsedGroups: { archived: true, lesson: true },
  termPool: {},
  termResizeObserver: null,
  activeSessionId: null,
  activeTabBySpec: {},
  hostPlatform: "",
  windowsBuild: null,
  workspaceMode: "spec", // "spec" | "reviewer"
  selection: 0,
};

export function getSpecSessions(sp) {
  if (!sp) return [];
  if (Array.isArray(sp.sessions) && sp.sessions.length > 0) return sp.sessions;
  return sp.session ? [sp.session] : [];
}

export function isSideTabSession(s) {
  return !!s && (s.mode === "verify" || s.mode === "chat");
}

export function getSpecMainSession(sp) {
  if (!sp) return null;
  if (sp.session && !isSideTabSession(sp.session)) return sp.session;
  return getSpecSessions(sp).find((s) => !isSideTabSession(s)) || null;
}

export function getSpecSideSessions(sp) {
  return getSpecSessions(sp).filter((s) => isSideTabSession(s));
}

export function upsertSpecSession(sp, sess) {
  if (!sp || !sess) return;
  if (!Array.isArray(sp.sessions)) {
    sp.sessions = sp.session ? [sp.session] : [];
  }
  const idx = sp.sessions.findIndex((s) => s.session_id === sess.session_id);
  if (idx >= 0) {
    sp.sessions[idx] = sess;
  } else if (isSideTabSession(sess)) {
    sp.sessions.push(sess);
  } else {
    const mainIdx = sp.sessions.findIndex((s) => !isSideTabSession(s));
    if (mainIdx >= 0) sp.sessions[mainIdx] = sess;
    else sp.sessions.unshift(sess);
  }
  if (!isSideTabSession(sess)) {
    sp.session = sess;
  }
}

export function aggregateSpecStatus(sp) {
  const list = getSpecSessions(sp);
  if (list.length === 0) return "none";
  const statuses = list.map((s) => s.status);
  if (statuses.includes("waiting")) return "waiting";
  if (statuses.includes("running")) return "running";
  if (statuses.includes("idle")) return "idle";
  if (statuses.includes("exited")) return "exited";
  return "none";
}

export function getActiveTabForSpec(sp) {
  if (!sp) return "main";
  const saved = state.activeTabBySpec[sp.slug] || sp.archive_job?.session_id;
  if (saved && saved !== "main") {
    const exists = getSpecSideSessions(sp).some((v) => v.session_id === saved);
    if (exists) return saved;
  }
  return "main";
}

export const lifetime = new AbortController();

export function listen(target, event, handler) {
  target.addEventListener(event, handler, { signal: lifetime.signal });
}
