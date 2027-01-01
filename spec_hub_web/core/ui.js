export function escapeHtml(str) {
  return String(str || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

export function showBanner(message, level = "info") {
  const el = document.getElementById("feedback-banner");
  el.textContent = message;
  el.className = `feedback-banner ${level}`;
  el.classList.remove("hidden");
  clearTimeout(showBanner._timer);
  showBanner._timer = setTimeout(() => el.classList.add("hidden"), 5500);
}

export function reportHookResults(hookResults) {
  if (!Array.isArray(hookResults) || hookResults.length === 0) return;
  const failed = hookResults.filter((r) => !r.ok);
  if (failed.length > 0) {
    showBanner(
      `Hook 警告: ${failed.map((r) => `[${r.plugin}] ${r.message}`).join("; ")}`,
      "warn"
    );
  } else {
    const msgs = hookResults
      .filter((r) => r.message)
      .map((r) => `[${r.plugin}] ${r.message}`)
      .join("; ");
    if (msgs) showBanner(msgs, "info");
  }
}
