
/* approval card, built the same wherever it shows (the chat or the squad page): its
   buttons answer it by number; typed text never does */
function approvalCard(frame){
  const id = frame.id, card = make("div", "approval"), parts = cardParts(frame);
  const detail = make("div", "detail"); detail.append(argList(parts.detail));
  card.dataset.id = id; card.tabIndex = -1;
  /* a card /approvals shows in Main says whose chat it is, and its "always here"
     is that chat's */
  const other = frame.from && frame.from !== "web:main";
  let from = "", hereIn = parts.hereIn;
  if (frame.from){
    const web = frame.from.startsWith("web:");  /* others chose their chat's name */
    const name = plainly(web ? threadTitle(frame.from) : chatNamed(frame.from));
    from = `From ${name}. `;
    card.dataset.from = frame.from;
    if (other) hereIn ||= name;
  }
  /* which of this chat's subagents asked, which its line above the box links to */
  const asker = frame.subagent && `Asked by the ${plainly(frame.subagent.name)} subagent. `;
  if (frame.subagent) card.dataset.subagent = frame.subagent.id;
  const reason = make("input", "reason");
  reason.placeholder = "Add a note (optional)"; reason.setAttribute("aria-label", "Note");
  const btns = make("div", "row");
  cardAnswers(parts.always, hereIn, parts.hereOnly).forEach(([answer, label, cls]) => {
    const b = make("button", cls, label); b.type = "button";
    b.onclick = () => answerCard(card, {id, answer, reason: reason.value});
    btns.appendChild(b);
  });
  card.append(make("h2", null, parts.title),
    make("p", "ref", from + (asker || "") + parts.ref), detail);
  if (parts.note) card.append(make("p", "note", parts.note));
  card.append(reason, btns);
  return card;
}

/* once a card is in the page: says so when its arguments run past their box */
function fitCard(card){
  const detail = card.querySelector(".detail");
  if (detail.scrollHeight > detail.clientHeight)
    detail.after(make("p", "note", "Scroll inside to see all of it."));
}

function addApproval(frame){
  dropEmpty(); resolveApproval(frame.id);  /* a replay never doubles a card */
  const card = approvalCard(frame);
  log.appendChild(card); fitCard(card);
  follow();
}

async function answerCard(card, body){
  const btns = [...card.querySelectorAll("button")];
  btns.forEach((b) => { b.disabled = true; });
  const failed = await postJSON("/approve", body);
  if (!failed) return;                      /* approval_resolved removes the card */
  if (failed === "no pending card"){
    card.remove(); notice("That request was already answered or has expired.");
    if (state.page) refreshPage();  /* the page's own row goes with the card */
    return;
  }
  btns.forEach((b) => { b.disabled = false; });
  notice(`Answer not sent: ${failed}.`, "bad");
}

/* whether the card was this chat's own: one Main only lists is not */
function resolveApproval(id){
  const card = log.querySelector(`.approval[data-id="${CSS.escape(String(id))}"]`);
  card?.remove();
  return !!card && (!card.dataset.from || card.dataset.from === "web:main");
}

/* ---- steps: a run of tool calls and thinking, folded to one line ---- */
const openCalls = new Set();   /* call ids the owner expanded */
const openGroups = new Set();  /* groups left open, keyed by their first call id */
const callCache = {};          /* call id -> a settled /history/tool answer */

const details = (cls, label) => {
  const d = make("details", cls), s = make("summary");
  s.append(span("label", label), span("hint")); d.appendChild(s); return d;
};
const setLabel = (d, text) => { d.querySelector(".label").textContent = text; };
const pre = (cls, text) => make("pre", cls, text);
function argList(pairs){
  const list = make("dl", "args");
  pairs.forEach(([k, v]) => {
    if (k) list.append(make("dt", null, k)); list.append(make("dd", k ? null : "only", v));
  });
  return list;
}

/* the group at the transcript's tail, or a new one */
function stepGroup(){
  const last = rowBox.lastElementChild;
  if (last && last.classList.contains("steps")) return last;
  dropEmpty();
  const g = details("steps", ""); g.append(make("div", "step-list"));
  g.tools = []; g.key = null;
  g.ontoggle = () => {
    if (g.key) g.open ? openGroups.add(g.key) : openGroups.delete(g.key);
    if (g.open) openedGroup(g);
  };
  rowBox.appendChild(g); return g;
}

/* say what each step was about; a lone step opens with its group */
// ponytail: one request per step, each loading the thread; send hints with
// /history if groups of dozens of steps feel slow.
async function openedGroup(g){
  const steps = [...g.lastChild.children];
  if (steps.length === 1) steps[0].open = true;
  for (const d of steps) if (d.showHint) await d.showHint();
}

/* one tool step; args and result load when it is opened */
function addTool(callId, name){
  const g = stepGroup(), d = details("step", capital(doneLabel(name, 1)));
  const body = make("div", "step-body"); d.appendChild(body);
  g.tools.push(name); if (!g.key && callId) g.key = callId;
  if (!callId){             /* results=off: the live view withholds the handle */
    body.append(make("p", "quiet", "Results are hidden while live in this chat\u2019s " +
      "settings. Reload to see this one."));
  } else {
    const tk = state.current;
    d.showHint = async () => {
      const r = await fetchCall(tk, callId);
      if (r?.status === "ok") d.querySelector(".hint").textContent = callHint(r.args);
    };
    d.dataset.callId = callId;
    d.ontoggle = () => {
      if (!d.open){ openCalls.delete(callId); return; }
      openCalls.add(callId); loadCall(tk, callId, body);
    };
    if (openCalls.has(callId)) d.open = true;   /* toggle fires: reloads it */
  }
  g.lastChild.appendChild(d); setLabel(g, groupLabel(g.tools));
  if (g.open) d.showHint?.(); else if (g.key && openGroups.has(g.key)) g.open = true;
  follow();
}

/* a text the owner got takes its tool step's place: the step goes, and so does its
   group when that was the only step in it */
function dropTool(callId){
  const d = log.querySelector(`.step[data-call-id="${CSS.escape(callId)}"]`);
  if (!d) return;
  const list = d.parentElement, g = list.parentElement;
  g.tools.splice([...list.children].indexOf(d), 1);
  d.remove();
  if (list.children.length) setLabel(g, groupLabel(g.tools)); else g.remove();
}

async function fetchCall(tk, callId){
  if (callCache[callId]) return callCache[callId];
  const t = encodeURIComponent(tk), c = encodeURIComponent(callId);
  const r = await getJSON(`/history/tool?thread=${t}&call_id=${c}`);
  if (r && r.status !== "pending") callCache[callId] = r;
  return r;
}

async function loadCall(tk, callId, body){
  const say = (t) => body.replaceChildren(make("p", "quiet", t));
  if (!callCache[callId]) say("Loading\u2026");
  const r = await fetchCall(tk, callId);
  if (!r) say("Couldn\u2019t load this step. Close and reopen it to try again.");
  else if (r.status === "pending") say("Still running. Reopen this to see the result.");
  else if (r.status !== "ok") say("No longer available: chief condensed this part of the chat.");
  else {
    body.replaceChildren(argList(argPairs(r.args)), pre("result", r.result || "(no output)"));
  }
}

/* one thinking step; returns its text node's holder for live deltas */
function addThinking(text){
  const g = stepGroup(), d = details("step", "Thinking");
  const body = make("div", "step-body thought", text); d.appendChild(body);
  g.lastChild.appendChild(d); setLabel(g, groupLabel(g.tools)); follow(); return body;
}
