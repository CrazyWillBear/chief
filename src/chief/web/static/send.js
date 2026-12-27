
const pending = {};  /* thread -> [{text, mode, seen}] sent, not yet taken */
const TOUCH = matchMedia("(pointer: coarse)").matches;
const PENDING_TAG = {queued: "Waiting its turn", injected: "Chief will see this next"};

/* only worth saying while a turn runs, when the two keys differ */
function renderHint(busy){
  el("hint").textContent = !busy || TOUCH ? ""
    : "Enter sends after this reply. Ctrl+Enter gets chief\u2019s attention now.";
}

/* grow the textarea with its text, up to a cap; past that it scrolls */
function fitInput(){
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, innerHeight * 0.4) + "px";
}
input.addEventListener("input", fitInput);

function renderPending(){
  const box = el("queued"); box.replaceChildren();
  (pending[state.current] || []).forEach((p) => {
    const d = make("div", "msg owner pending");
    d.append(make("div", "body", p.text), span("ptag", PENDING_TAG[p.mode]));
    box.appendChild(d);
  });
  follow();
}

/* stored owner rows only: reconcilePending compares against stored history */
function ownerRows(text){
  return [...log.querySelectorAll(".msg.owner:not(.eph)")]
    .filter((d) => d.raw === text).length;
}

/* an inbound frame: the turn took the text, so it moves into the transcript */
function onInbound(thread, text){
  if (settlePending(pending[thread] || [], text)) renderPending();
  addMsg("owner", text);
}

async function send(interrupt){
  if (acceptCompletion()) return;
  const text = input.value.trim(); if (!text || input.disabled) return;
  const s = sessionOf(state.current);
  if (s && s.send_guard && !await ask(
    `Send in ${threadTitle(s.thread)}\u2019s chat?`,
    `This is a chat with someone else on ${CHANNEL_NAMES[s.channel] || s.channel}. ` +
    "Your message goes to chief, and chief\u2019s reply shows only here. Nothing " +
    "reaches them unless chief messages them itself.", "Send to chief")) return;
  const tk = nameDraft(text);
  /* a slash command is answered at once and never stored: show it now (its
     answer can beat this request's reply) as a client-only row */
  const cmd = text.startsWith("/") ? addEph("owner", text) : null;
  if (cmd) (sentCmds[tk] ||= []).push(cmd);
  const item = cmd ? null
    : {text, mode: interrupt ? "injected" : "queued", seen: ownerRows(text)};
  if (item){ (pending[tk] ||= []).push(item); renderPending(); }
  input.value = ""; fitInput(); hidePop(); toBottom();
  let outcome = null, reason = "can't reach chief";
  try {
    const r = await fetch("/send", {method: "POST",
      headers: {"content-type": "application/json"},
      body: JSON.stringify({thread: tk, text, interrupt})});
    if (r.ok) outcome = await r.text(); else reason = await r.text();
  } catch (err) { /* network down: treated like a refusal below */ }
  if (item && (outcome === "injected" || outcome === "queued")){
    item.mode = outcome;           /* an idle thread turns an interrupt into a turn */
  } else {
    const q = pending[tk] || [], i = q.indexOf(item);
    if (i >= 0) q.splice(i, 1);
    if (cmd && outcome !== "command"){             /* no answer coming */
      const w = sentCmds[tk] || [], j = w.indexOf(cmd);
      if (j >= 0) w.splice(j, 1);
    }
    if (!outcome){                              /* failed: keep the draft */
      if (cmd) dropEph(tk, cmd);
      if (!input.value){ input.value = text; fitInput(); }
      notice(`Not sent: ${reason || "server error"}.`, "bad");
    }
  }
  if (tk === state.current) renderPending();
}

el("f").onsubmit = (e) => { e.preventDefault(); send(TOUCH); };
input.addEventListener("keydown", (e) => {
  const act = composerKey(e, TOUCH); if (!act) return;
  e.preventDefault(); send(act === "interrupt");
});
