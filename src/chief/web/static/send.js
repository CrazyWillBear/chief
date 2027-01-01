
const pending = {};  /* thread -> [{text, mode, seen, sent}] sent, not yet taken */
const TOUCH = matchMedia("(pointer: coarse)").matches;

/* grow the textarea with its text, up to a cap; past that it scrolls */
function fitInput(){
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, innerHeight * 0.4) + "px";
}
input.addEventListener("input", fitInput);

/* the message box holds one text for the chats and one for each squad's group chat, so
   words meant for a session are never posted to a group. The chats' is under "" */
const boxTexts = {};
let boxFor = "";
const boxText = (owner) => owner === boxFor ? input.value : boxTexts[owner] ?? "";
function setBoxText(owner, text){
  if (owner !== boxFor){ boxTexts[owner] = text; return; }
  input.value = text; fitInput(); showWakes();
}
function useBox(owner){
  if (owner === boxFor) return;
  commandPop.hide(); namePop.hide();
  boxTexts[boxFor] = input.value; boxFor = owner; setBoxText(owner, boxTexts[owner] ?? "");
}

function renderPending(){
  const list = pending[state.current] || [], next = nextQueued(list);
  el("queued").replaceChildren(...list.map((p) => {
    const d = make("div", "msg owner pending");
    d.append(make("div", "body", p.text), pendingTag(p, p === next)); return d;
  }));
  if (list.length) follow();
}
function pendingTag(p, isNext){
  if (p.mode === "injected") return span("ptag", "Chief will see this next");
  if (!isWorking()) return span("ptag", "Waiting its turn");
  const b = make("button", "ptag",
    isNext && !TOUCH ? "Ctrl+Enter to send now" : "Send now");
  b.type = "button"; b.onclick = () => { sendNow(p); if (!TOUCH) input.focus(); };
  return b;
}

/* hand a queued message to the running turn instead of leaving it to wait */
async function sendNow(p){
  const tk = state.current;
  await p.sent;                       /* the server must have it queued first */
  if (p.mode !== "queued" || !(pending[tk] || []).includes(p)) return;
  p.mode = "injected"; renderPending();
  /* refused: its own turn just began, or none can take it. It is still queued. */
  if (await postJSON("/send/now", {thread: tk, text: p.text})){
    p.mode = "queued"; renderPending();
  }
}

/* the messages the session read that are on screen, which history gives the owner's
   role: the owner's own, and those of the group chat */
const ownerRows = () =>
  [...log.querySelectorAll(".msg:is(.owner,.group):not(.eph,.mail)")];

/* an inbound frame: the turn took the text, so it moves into the transcript */
function onInbound(f){
  if (settleInbound(pending[f.thread] || [], f)) renderPending();
  addOwner(f);
}

async function send(interrupt){
  if (commandPop.take() || namePop.take()) return;
  if (state.group) return postToGroup();
  const text = input.value.trim(); if (!text || input.disabled) return;
  const chat = state.current, box = boxFor, s = sessionOf(chat);
  if (s && s.send_guard && !await ask(
    `Send in ${threadTitle(s.thread)}\u2019s chat?`,
    `This is a chat with someone else on ${CHANNEL_NAMES[s.channel] || s.channel}. ` +
    "Your message goes to chief, and chief\u2019s reply shows only here. Nothing " +
    "reaches them unless chief messages them itself.", "Send to chief")) return;
  /* the page can move to another chat while it asks */
  if (state.group || state.current !== chat || boxFor !== box) return;
  const tk = nameDraft(text);
  /* a slash command is answered at once and never stored: show it now (its
     answer can beat this request's reply) as a client-only row */
  const cmd = text.startsWith("/") ? addEph("owner", text) : null;
  if (cmd) (sentCmds[tk] ||= []).push(cmd);
  const item = cmd ? null
    : {text, mode: interrupt ? "injected" : "queued", 
      seen: ownerRows().filter((d) => d.raw === text).length};
  if (item){ (pending[tk] ||= []).push(item); renderPending(); }
  input.value = ""; fitInput(); commandPop.hide(); toBottom();
  let outcome = null, reason = "can't reach chief", settled;
  if (item) item.sent = new Promise((done) => { settled = done; });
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
      if (!boxText("")) setBoxText("", text);
      notice(`Not sent: ${reason || "server error"}.`, "bad");
      loadSessions();  /* the chat may have joined a squad since */
    }
  }
  settled?.();
  if (tk === state.current) renderPending();
}

el("f").onsubmit = (e) => { e.preventDefault(); send(TOUCH); };
input.addEventListener("keydown", (e) => {
  const act = composerKey(e, TOUCH); if (!act) return;
  e.preventDefault();
  if (act === "interrupt" && !TOUCH && !state.group && !input.value.trim()){
    const next = nextQueued(pending[state.current] || []); if (next) sendNow(next);
  } else send(act === "interrupt");
});
