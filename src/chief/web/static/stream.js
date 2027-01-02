
/* The transcript on screen is a copy of what the server stored. Frames keep it
   current; resync() compares it with history and repaints when they differ: on
   every (re)connect, and after each turn, so a frame lost on the way costs
   nothing. While history loads, frames wait in `held`. */
let runningTurn = null;
let es = null, lastFrame = 0, held = null, resyncSeq = 0, retry = null;
let loaded = false;    /* whether the last history load worked */
let live = null, liveThink = null, pinned = true;
let finals = [];       /* rows made by final frames since the last resync */
const ephemeral = {};  /* thread -> [{after, role, text, node}] never stored */
const sentCmds = {};   /* thread -> this tab's command rows awaiting answers */
const STALE_MS = 40000;  /* well above HEARTBEAT_SECONDS in live.py */

scroller.addEventListener("scroll", () => {
  pinned = nearBottom(scroller); if (pinned) el("jump").hidden = true;
  if (scroller.scrollTop < TOP_MARGIN) fillOlder();
});
el("jump").onclick = () => toBottom();
function follow(){
  if (rowBox !== log) return;  /* older rows land above the view: it stays put */
  if (pinned) scroller.scrollTop = scroller.scrollHeight;
  else el("jump").hidden = false;
}
function toBottom(){
  pinned = true; scroller.scrollTop = scroller.scrollHeight; el("jump").hidden = true;
}
/* what the running turn is doing, or null when none is */
function working(label){
  const changed = isWorking() !== !!label;
  el("working").hidden = !label; if (label) el("working-label").textContent = label;
  if (changed){ renderPending(); turnChanged(); }  /* only a running turn can be interrupted */
}
const isWorking = () => !el("working").hidden;

/* a row the server never stores: shown now, re-placed after each repaint. Its
   place is the end of the turn it was made in: `after` that many of the owner's
   messages, which live frames and history always agree on */
function addEph(role, text){
  const e = {after: ownerRows().length, role, text};
  (ephemeral[state.current] ||= []).push(e); e.node = ephNode(e); return e;
}
function ephNode(e){
  const row = addMsg(e.role, e.text); row.classList.add("eph"); return row;
}
function dropEph(tk, e){
  const list = ephemeral[tk] || [], i = list.indexOf(e);
  if (i >= 0) list.splice(i, 1);
  if (e.node) e.node.remove();
}
function placeEphemeral(tk){
  const owners = ownerRows();
  ephemeral[tk] = liveEphemeral(ephemeral[tk] || [], owners.length);
  ephemeral[tk].forEach((e) => {
    e.node = ephNode(e);
    const ref = owners[e.after]; if (ref) log.insertBefore(e.node, ref);
  });
}
/* an error or notice arrives like a reply but may never be stored: keep its row,
   until history has it (a restart's notice is recorded later) */
function keepUnstored(tk, rows){
  const stored = rows.filter((r) => r.role === "chief").map((r) => squash(r.text));
  (ephemeral[tk] || []).filter((e) => e.kept && stored.includes(squash(e.text)))
    .forEach((e) => dropEph(tk, e));
  finals.forEach(({row, text}) => {
    if (!row.isConnected || stored.some((s) => s.includes(squash(text)))) return;
    const after = ownerRows().filter((o) =>
      o.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING).length;
    row.classList.add("eph");
    (ephemeral[tk] ||= []).push({after, role: "chief", text, node: row, kept: true});
  });
  finals = [];
}

function bumpThread(thread){
  rowChanges++;
  const i = state.sessions.findIndex((s) => s.thread === thread);
  if (i >= 0){
    const [s] = state.sessions.splice(i, 1);
    s.last = new Date().toISOString(); state.sessions.unshift(s);  /* newest first */
    renderBuffers();
  }
  /* whether this is news is the server's call, from the read marks: refetch */
  loadSessions();
}

/* one history row, painted the way the live frame it came from was */
function addRow(r){
  if (r.role === "tool") addTool(r.call_id, r.name);
  else if (r.role === "thinking") addThinking(r.text);
  else if (r.role === "owner") addOwner(r);
  else if (r.role === "shortened") addLine(r);
  else addMsg(r.role, r.text, r.unsent);
}

function paint(tk, rows, gap){
  const top = scroller.scrollTop, wasPinned = pinned;
  const anchor = gap && viewAnchor();
  /* an open card outlives turns and is not in history: carry it over */
  const cards = [...log.querySelectorAll(".approval")];
  live = null; liveThink = null; log.replaceChildren();
  rows.forEach(addRow);
  keepOlder(tk, cursorOf(rows), gap);
  placeEphemeral(tk);
  log.append(...cards);
  if (!log.children.length) showEmpty();
  if (wasPinned) toBottom();
  else if (anchor) moveTo(anchor);
  else scroller.scrollTop = top;
  fillOlder();
}

const shownRows = () => [...log.querySelectorAll(".msg:not(.eph), .shortened")]
  .map((n) => n.classList.contains("shortened") ? {role: "shortened", summary: n.raw}
    : {role: n.classList.contains("chief") ? "chief" : "owner", text: n.raw});

/* a turn ended, or chief said something outside one: is it stored? */
const needsResync = (f) => f.type === "tick" || (f.type === "final" && !isWorking());

/* only the newest call may act, so a slow fetch can't overwrite a later one */
async function resync(tk, repaint){
  const seq = ++resyncSeq; held ||= [];
  let rows = await getJSON("/history?thread=" + encodeURIComponent(tk));
  if (seq !== resyncSeq) return;
  if (rows) keepUnstored(tk, rows);
  const paintNow = !!rows && (repaint || !sameTranscript(shownRows(), rows));
  /* a shortening that folded rows on screen: those rows come from history, above the line */
  const gap = paintNow ? await foldedSince(tk, cursorOf(rows)) : null;
  if (seq !== resyncSeq) return;
  /* without those rows the page can't follow the shortening: it stays as it is */
  if (gap === false) rows = null;
  loaded = !!rows;
  const frames = held, shown = ownerRows().length; held = null;
  if (rows){
    if (paintNow) paint(tk, rows, gap);
    reconcilePending(pending[tk] || [],
      rows.filter((r) => r.role === "owner").map((r) => r.text));
    renderPending();
  } else notice("Couldn\u2019t load this chat. Chief may be restarting.", "bad");
  const from = rows ? firstUnstored(frames, rows, shown) : 0;
  frames.forEach((f, i) => { track(f); if (i >= from) render(f); });
  /* the history is stored now, so what has come in on screen is read */
  if (rows && onScreen(tk)) seen(tk);
  /* this history may predate what came in meanwhile */
  if (frames.some(needsResync)) resync(tk);
}

/* subscribe first, then load history (in onopen): nothing falls between them */
function connect(tk){
  if (es) es.close();
  clearTimeout(retry); lastFrame = Date.now(); resyncSeq++;
  const draft = !!sessionOf(tk)?.draft;  /* nothing stored, but other chats move */
  held = draft ? null : []; loaded = draft;
  const src = es = new EventSource(
    "/events" + (draft ? "" : "?thread=" + encodeURIComponent(tk)));
  src.onopen = () => {
    if (src !== es) return;
    /* squad and chat changes made before this went to no one: refetch them */
    loadSessions(); refreshPage();
    setConn("live", "Connected"); lastFrame = Date.now();
    if (draft) return;
    /* the server replays every open card, so one answered meanwhile goes */
    log.querySelectorAll(".approval").forEach((c) => c.remove());
    resync(tk, true);
  };
  src.onerror = () => {
    if (src !== es) return;
    setConn("down", "Reconnecting\u2026");
    /* a refused stream is not retried by the browser */
    if (src.readyState === EventSource.CLOSED){
      getJSON("/commands");   /* an expired login goes to the login page */
      retry = setTimeout(() => { if (src === es) connect(tk); }, 3000);
    }
  };
  src.onmessage = (e) => { if (src === es) onFrame(JSON.parse(e.data)); };
}
function setConn(cls, text){
  el("conn").className = cls; el("conn-label").textContent = text;
  el("offline").hidden = cls !== "down";
}

/* a sleeping laptop leaves a socket that looks open and says nothing */
const isStale = () => Date.now() - lastFrame > STALE_MS;
function checkStale(){
  if (es && !document.hidden && isStale()) connect(state.current);
}
setInterval(checkStale, 5000);
document.addEventListener("visibilitychange", checkStale);
/* back in view with news waiting in the open chat: the refetch marks it read */
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && unread.has(state.current)) loadSessions();
});
addEventListener("online", checkStale);

function openThread(tk){
  log.replaceChildren(); resetOlder(null, null); resetBox(tk);
  finals = []; live = null; liveThink = null; pinned = true;
  working(null); renderPending();
  if (sessionOf(tk)?.draft) showEmpty();
  connect(tk);
}

function onFrame(f){
  lastFrame = Date.now();
  if (f.type === "squads"){ loadSessions(); refreshPage(); return; }
  /* a chat was read in some tab, or on the phone: the server says what is still unread */
  if (f.type === "read"){ loadSessions(); return; }
  /* a member's card, task, turn or reading moved on: the open squad page re-reads */
  if (f.type === "activity"){ refreshPage(f.thread); return; }
  if (f.type === "tick"){ bumpThread(f.thread); refreshPage(f.thread); }
  if (f.type === "pin"){ showPin(f.thread, f.pinned); return; }
  if (f.type === "order"){ showOrder(f.order); return; }
  if (f.type === "session_status"){ setStatus(f.thread, f); return; }
  if (f.thread !== state.current) return;
  if (f.turn) runningTurn = f.turn;  /* the one Stop stops */
  /* what the message box shows is no part of the transcript: it waits for nothing */
  if (f.type === "composer"){ onComposer(f); return; }
  if (f.type === "subagents"){ onRuns(f.subagents); return; }
  /* cards are never in history, so they don't wait for it */
  if (f.type === "approval"){
    addApproval(f); drawRuns();
    /* another chat's card, listed here, is not what this turn waits on */
    if (isWorking() && !f.from) working("Waiting for your answer");
  } else if (f.type === "approval_resolved"){
    const here = resolveApproval(f.id); drawRuns();
    if (here && isWorking()) working("Working");
  }
  else if (held) held.push(f);
  else {
    track(f); render(f);
    if (needsResync(f)) resync(f.thread);
  }
}

/* the "chief is ..." line follows every frame, drawn or not */
function track(f){
  if (f.type === "tick") working(null);
  else if (f.type === "status" && !f.busy) working(null);
  else if (f.type === "status" || f.type === "turn"){
    if (!isWorking()) working("Working");  /* a finer label stays */
  }
  else if (f.type === "inbound" || f.type === "thinking") working("Thinking");
  else if (f.type === "tool") working(liveLabel(f.name));
  else if (f.type === "delta") working("Writing");
}

function render(f){
  if (f.type === "command"){ onCommand(f); return; }  /* beside a turn, not in it */
  if (!["inbound", "tool", "text", "thinking", "delta", "final"].includes(f.type)) return;
  /* any frame but more thinking ends the thinking block; inbound/tool/thinking
     close the streaming bubble, so later text lands below them as history has it */
  if (f.type !== "thinking") liveThink = null;
  if (f.type === "inbound"){ live = null; onInbound(f); }
  else if (f.type === "tool"){ live = null; addTool(f.call_id, f.name); }
  else if (f.type === "text"){ live = null; dropTool(f.call_id); addMsg("chief", f.text); }
  else if (f.type === "thinking"){
    live = null; if (!liveThink) liveThink = addThinking("");
    liveThink.textContent += f.text;
  }
  else if (f.type === "delta"){
    if (!live) live = addMsg("chief", "", f.unsent);
    setBody(live, live.raw + f.text);  /* re-parse: marks span deltas */
  } else onFinal(f);
  follow();
}

function onFinal(f){
  if (!f.text.trim()){ live = null; return; }
  const text = live && finalText(live.raw, f.text);
  if (text != null) setBody(live, text);
  else {
    /* cut off by an error: what had streamed may not be stored either */
    if (live) finals.push({row: live, text: live.raw});
    live = addMsg("chief", f.text, f.unsent);
  }
  finals.push({row: live, text: f.text}); live = null;
}

/* a slash command's answer: never stored, so the command and its answer are
   client-only rows. Idle, the thread repaints first — /clear and /compact
   rewrite what is stored. A command sent from elsewhere arrives the same way. */
async function onCommand(f){
  const tk = f.thread, sent = sentCmds[tk] || [];
  /* by text: one that runs a skill starts a turn and never gets an answer */
  const i = sent.findIndex((e) => e.text === f.command);
  if (i >= 0) dropEph(tk, sent.splice(i, 1)[0]);
  /* a queued message can be refused too, if its chat joined a squad meanwhile */
  if (settlePending(pending[tk] || [], f.command)) renderPending();
  if (/^\/squad\b/.test(f.command)) loadSessions();
  if (!live && !isWorking()) await resync(tk, true);
  if (tk !== state.current) return;
  addEph("owner", f.command); if (f.text) addEph("chief", f.text);
  log.append(...log.querySelectorAll(".approval[data-from]"));  /* under their count */
  follow();
}
