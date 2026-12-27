const el = (id) => document.getElementById(id);
const log = el("log"), scroller = el("scroll"), input = el("input"),
  pop = el("complete");
const state = {current: null, sessions: [], commands: [], matches: [], sel: -1};
const unread = new Set();
const snippets = {};  /* thread -> last reply preview, shown in the sidebar */

/* a group has no core send path (imsg only) — the one view-only case */
const isGroup = (s) => !!s && s.channel === "imessage" && GROUP_RE.test(s.thread);
const sessionOf = (tk) => state.sessions.find((s) => s.thread === tk);
const make = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};
const span = (cls, text) => make("span", cls, text);

/* null on any failure; an expired login goes back to the login page */
async function getJSON(url){
  try {
    const r = await fetch(url);
    if (r.status === 401) location.reload();
    return r.ok ? await r.json() : null;
  } catch (err) { return null; }
}

/* the failure text, or null when the POST was accepted */
async function postJSON(url, body){
  try {
    const r = await fetch(url, {method: "POST",
      headers: {"content-type": "application/json"}, body: JSON.stringify(body)});
    return r.ok ? null : (await r.text()) || "server error";
  } catch (err) { return "can't reach chief"; }
}

/* a short-lived line above the composer: failures the owner must see */
let toastTimer = null;
function notice(text, kind){
  const t = el("toast"); t.textContent = text; t.className = kind || "";
  t.hidden = false; clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 6000);
}

/* a yes/no dialog; resolves to whether the owner went ahead */
function ask(title, body, action){
  const d = el("ask");
  el("ask-title").textContent = title; el("ask-body").textContent = body;
  el("ask-ok").textContent = action; d.returnValue = ""; d.showModal();
  return new Promise((done) => {
    d.onclose = () => done(d.returnValue === "ok");
  });
}

function renderHeader(){
  const s = sessionOf(state.current), ro = isGroup(s);
  el("title").textContent = threadTitle(state.current);
  document.title = threadTitle(state.current) + " \u2013 Chief";
  el("model").textContent = (s && s.model) || "Default model";
  el("policy-btn").hidden = !!(s && s.draft);
  el("readonly").hidden = !ro; el("f").hidden = ro; el("hint").hidden = ro;
  input.disabled = ro;
}

function switchTo(tk){
  state.current = tk; unread.delete(tk);
  renderHeader(); renderBuffers(); closeDrawer(); openThread(tk);
  if (!sessionOf(tk)?.draft) loadPolicy(tk);
  if (!input.disabled) input.focus();
}

const dropEmpty = () => log.querySelector(".empty")?.remove();

const STARTERS = ["What are you keeping an eye on for me?",
  "Remind me about something tomorrow morning", "What can you do?"];
function showEmpty(){
  const box = make("div", "empty");
  box.append(make("h2", null, "What do you need?"));
  STARTERS.forEach((text) => {
    const b = make("button", null, text); b.type = "button";
    b.onclick = () => { input.value = text; fitInput(); input.focus(); };
    box.append(b);
  });
  log.replaceChildren(box);
}

/* the body is the row's last child, and row.raw its unrendered text */
function setBody(row, text){
  row.raw = text;
  /* only chief's replies are markdown; the owner's text stays literal */
  if (row.classList.contains("chief")) setMarkdown(row.lastChild, text);
  else row.lastChild.textContent = text;
}
function addMsg(role, text){
  dropEmpty();
  const row = make("div", "msg " + role);
  row.append(span("sr", role === "owner" ? "You: " : "Chief: "),
    make("div", role === "chief" ? "body md" : "body"));
  setBody(row, text); log.appendChild(row); follow(); return row;
}

/* ---- slash-command completion ---- */
function showPop(){
  const q = input.value;
  state.matches = (q.startsWith("/") && !/\s/.test(q))
    ? state.commands.filter((c) => c.startsWith(q)) : [];
  if (!state.matches.length){ hidePop(); return; }
  state.sel = 0; pop.hidden = false; pop.replaceChildren();
  state.matches.forEach((c, i) => {
    const li = make("li", i === 0 ? "sel" : "");
    li.append(span("hit", c.slice(0, q.length)), span(null, c.slice(q.length)));
    li.onmousedown = (ev) => {
      ev.preventDefault(); state.sel = i; acceptCompletion();
    };
    pop.appendChild(li);
  });
}
function hidePop(){ pop.hidden = true; state.matches = []; state.sel = -1; }
function moveSel(step){
  const items = pop.children; if (!items.length) return;
  items[state.sel]?.classList.remove("sel");
  state.sel = (state.sel + step + items.length) % items.length;
  items[state.sel].classList.add("sel");
  items[state.sel].scrollIntoView({block: "nearest"});
}
function acceptCompletion(){
  if (pop.hidden || state.sel < 0) return false;
  if (!completes(input.value, state.matches[state.sel])){ hidePop(); return false; }
  input.value = state.matches[state.sel] + " "; hidePop(); fitInput(); input.focus();
  return true;
}

input.addEventListener("input", showPop);
input.addEventListener("blur", hidePop);
input.addEventListener("keydown", (e) => {
  if (pop.hidden) return;
  if (e.key === "ArrowDown"){ e.preventDefault(); moveSel(1); }
  else if (e.key === "ArrowUp"){ e.preventDefault(); moveSel(-1); }
  else if (e.key === "Tab"){ e.preventDefault(); acceptCompletion(); }
  else if (e.key === "Escape"){ e.preventDefault(); hidePop(); }
});

/* Alt+digit opens that chat, counting from the top of the list */
document.addEventListener("keydown", (e) => {
  if (e.altKey && /^[1-9]$/.test(e.key)){
    const s = state.sessions[e.key - 1];
    if (s){ e.preventDefault(); switchTo(s.thread); }
  }
});

async function getText(url){
  try { const r = await fetch(url); return r.ok ? (await r.text()).trim() : null; }
  catch (err) { return null; }
}
async function monitors(){
  const t = await getText("/monitors"); if (t == null) return;
  const items = t === "none" ? [] : t.split(/; (?=#\d+ )/);
  const box = el("monitors"); box.hidden = !items.length;
  box.firstElementChild.textContent =
    `Watching ${items.length} thing${items.length === 1 ? "" : "s"}`;
  box.lastElementChild.replaceChildren(
    ...items.map((i) => make("li", null, i.replace(/^#\d+ /, ""))));
}
/* Automatic login breaks silently after an OS update: show it, don't infer it. */
async function posture(){
  const t = await getText("/posture"); if (t == null) return;
  el("posture").hidden = t === "ok"; el("posture").textContent = t;
}

/* ---- boot: deferred so every script part's top level has run ---- */
queueMicrotask(async () => {
  state.commands = await getJSON("/commands") || [];
  await loadSessions();
  const poll = () => { monitors(); posture(); };
  poll(); setInterval(poll, 10000);
  setInterval(renderBuffers, 60000);  /* the relative times move on */
});
