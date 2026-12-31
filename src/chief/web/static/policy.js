
const polDeltas = el("pol-deltas"), polTools = el("pol-tools"),
  polResults = el("pol-results"), polGuard = el("pol-guard"),
  polSrc = el("pol-src"), polReset = el("pol-reset");

const polControls = [polDeltas, polTools, polGuard, polResults, polReset];
let polThread = null;  /* the chat they show: until it is read, none can be changed */

function renderPolicy(p, isOverride){
  polDeltas.checked = p.deltas; polTools.checked = p.tools;
  polResults.value = p.results; polGuard.checked = p.send_guard;
  polSrc.textContent = isOverride ? "Changed for this chat."
    : "These are the defaults.";
  polReset.hidden = !isOverride;
}

const lockPolicy = (locked) => polControls.forEach((c) => { c.disabled = locked; });

async function loadPolicy(tk){
  if (polThread !== tk){ polThread = null; lockPolicy(true); }
  if (sessionOf(tk)?.draft) return;  /* no stored settings until its first turn */
  const p = await getJSON("/policy?thread=" + encodeURIComponent(tk));
  if (!p || !p.resolved || tk !== state.current) return;
  renderPolicy(p.resolved, p.override != null);
  polThread = tk; lockPolicy(!!finishedOf(tk));
}

async function savePolicy(policy){
  const tk = state.current;
  const reason = await postJSON("/policy", {thread: tk, policy});
  if (reason) notice(`Settings not saved: ${reason}.`, "bad");
  else notice("Saved.");
  loadPolicy(tk);
  // Refresh the cached send_guard so the send confirm honors the just-saved
  // policy — /sessions recomputes it server-side (guard_audience).
  loadSessions();
}

function currentPolicy(){
  return {deltas: polDeltas.checked, tools: polTools.checked,
    results: polResults.value, send_guard: polGuard.checked};
}

[polDeltas, polTools, polGuard, polResults].forEach(
  (i) => i.onchange = () => savePolicy(currentPolicy()));
polReset.onclick = () => savePolicy(null);
