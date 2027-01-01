sp => {
  // Presentation only. This snapshot always has the approval session in front.
  const get = id => document.getElementById(id);
  const title = document.createElement("strong");
  title.textContent = sp.title;
  title.title = sp.title;
  get("ws-code").before(sp.project);
  get("ws-code").after(title);
  get("btn-create-spec").className = get("btn-stage-action").className = "btn btn-ghost";
  const wf = sp.workflow;
  for (const phase of sp.phases) {
    const node = document.querySelector('[data-phase-id="' + phase.id + '"]');
    const prefix = phase.id === wf.wf ? "当前 " : phase.completed ? "✓ " : "";
    const label = document.createElement("span");
    label.textContent = phase.title;
    node.replaceChildren(prefix + phase.id, label, phase.done + "/" + phase.total);
  }
  document.querySelector(".stepper-track .btn").remove();
  document.querySelector(".wf-status-pills").textContent =
    "第 " + wf.review_round + "/" + wf.max_rounds + " 轮审查  ·  " + wf.gate_reason;
  document.querySelector(".term-tab-label").textContent = "主会话";
  const agent = document.createElement("strong");
  agent.textContent = sp.session.agent + " · " + sp.session.effort;
  document.querySelector(".terminal-tabs-header .pane-tools").prepend(agent);
  sampleTerm.options.theme = {background:"#f6f8fc", foreground:"#202938", cursor:"#2856ba"};
  // Only for the known unified diff fixture. No general parser in P1.
  let oldLine, newLine;
  for (const row of get("doc-diff").children) {
    if (row.matches(".meta")) continue;
    if (row.matches(".hunk")) {
      const match = row.textContent.match(/^@@ -(\d+),\d+ \+(\d+),/);
      oldLine = Number(match[1]);
      newLine = Number(match[2]);
      continue;
    }
    row.dataset.line = row.matches(".del") ? oldLine : newLine;
    if (!row.matches(".add")) oldLine++;
    if (!row.matches(".del")) newLine++;
  }
  for (const [kind, sign] of [["add", "+"], ["del", "−"]]) {
    const stat = document.createElement("b");
    stat.className = kind;
    stat.textContent = sign + document.querySelectorAll(".doc-diff-line." + kind).length;
    get("btn-doc-diff").append(stat);
  }
}
