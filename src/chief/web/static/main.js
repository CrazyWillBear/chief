const el = (id) => document.getElementById(id);
const log = el("log"), scroller = el("scroll"), input = el("input");
let rowBox = log;  /* where new rows land: the log, or a fragment of older rows */
const state = {current: null, sessions: [], squads: [], models: [], finished: [],
  commands: [],
  order: [], view: "mine",  /* the owner's order, and whether it or "latest" shows */
  problems: {},  /* why the server would refuse a chat as a squad's leader or member */
  proxied: [], outside: [],  /* the chats with a proxy, and those with other people */
  page: null, pageKey: null,  /* the open squad: the panel is its */
  group: false,  /* whether its group chat is in the middle, in place of a chat */
  settings: false};  /* whether the settings page is open there instead */
/* a squad's group chat or the settings page is open in place of the chat */
const covered = () => state.group || state.settings;
const unread = new Set();
/* the chat the owner is looking at: open, in a visible tab, with no page over it */
const onScreen = (tk) => !!tk && tk === state.current && !covered() && !document.hidden;
/* the page has shown all the server has sent: its stream is open, its history loaded,
   no frame waits for history, and the last one is recent */
const isCurrent = () =>
  es?.readyState === EventSource.OPEN && loaded && !held && !isStale();
/* the owner has seen the chat: the server keeps the mark, and every tab hears of it */
function seen(tk){
  unread.delete(tk); renderBuffers();
  postJSON("/read", {thread: tk});
}

/* a group has no core send path (imsg only) — the one view-only case */
const isGroup = (s) => !!s && s.channel === "imessage" && GROUP_RE.test(s.thread);
const sessionOf = (tk) => state.sessions.find((s) => s.thread === tk);
/* a temporary session whose job is done: it can only be read */
const finishedOf = (tk) => state.finished.find((f) => f.thread === tk);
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
async function postJSON(url, body, onText){
  try {
    const r = await fetch(url, {method: "POST",
      headers: {"content-type": "application/json"}, body: JSON.stringify(body)});
    const text = await r.text();
    /* a 202 is a question to put first, with nothing done */
    if (r.ok && text && onText) r.status === 202 ? onText(text, true) : onText(text);
    return r.ok ? null : text || "server error";
  } catch (err) { return "can't reach chief"; }
}

/* a short-lived line above the composer: failures the owner must see, and with `undo`
   a change that can be taken back, which stays longer, and while in use */
let toastTimer = null;
function notice(text, kind, undo){
  const t = el("toast"); t.textContent = text; t.className = kind || "";
  const hide = () => {
    if (undo && t.matches(":hover,:focus-within")) toastTimer = setTimeout(hide, 2000);
    else t.hidden = true;
  };
  if (undo){
    const b = make("button", "link", "Undo"); b.type = "button";
    b.onclick = () => { clearTimeout(toastTimer); t.hidden = true; undo(); };
    t.append(" ", b);
  }
  t.hidden = false; clearTimeout(toastTimer);
  toastTimer = setTimeout(hide, undo ? 12000 : 6000);
}

/* a yes/no dialog; resolves to the button the owner chose: "ok", "keep" (a schedules
   question's No), or "" for Cancel, which `keep` words. schedules is {question, list}: it asks what happens
   to them, Yes being the answer that is focused */
function ask(title, body, action, schedules = null, keep = "Cancel"){
  const d = el("ask");
  el("ask-title").textContent = title; el("ask-body").textContent = body;
  el("ask-schedules").hidden = !schedules; el("ask-no").hidden = !schedules;
  el("ask-more").open = false;
  if (schedules){
    el("ask-question").textContent = schedules.question;
    el("ask-list").textContent = schedules.list;
  }
  el("ask-ok").textContent = schedules ? "Yes" : action;
  el("ask-cancel").textContent = keep;
  d.returnValue = ""; d.showModal();
  if (schedules) el("ask-ok").focus();
  return new Promise((done) => {
    d.onclose = () => done(d.returnValue);
  });
}

function renderHeader(){
  renderPanelIcon(); renderComposer();
  if (state.page) return pageHeader();
  if (state.settings) return settingsHeader();
  const s = sessionOf(state.current), done = finishedOf(state.current);
  el("title").textContent = threadTitle(state.current);
  el("title").title = s && s.channel !== "web" ? state.current : "";
  document.title = threadTitle(state.current) + " \u2013 Chief";
  el("model").textContent = done ? "Finished in " + done.squad : "";
}

/* the message box, and whom it writes to: the squad, its leader or the open chat. A
   chat that can only be read has a line in its place */
function renderComposer(){
  const done = !state.group && !!finishedOf(state.current);
  const others = !state.group && isGroup(sessionOf(state.current));
  el("readonly").hidden = !others; el("finishedonly").hidden = !done;
  el("f").hidden = input.disabled = others || done;
  const lead = state.page && !state.group  /* a group chat can open before any chat */
    && `Message ${threadTitle(state.current)}, who leads ${state.page}`;
  input.placeholder = state.group ? "Message the squad, or @ someone"
    : lead || "Message chief";
  input.setAttribute("aria-label",
    state.group ? `Message squad ${state.page}` : lead || "Message");
  placeBox(others, done);
  showWakes();
}

/* what a running turn wrote on screen is read, though its tick is still to come;
   news the page has not caught up with is not */
function leaveChat(){
  if (onScreen(state.current) && isCurrent()) seen(state.current);
}

function switchTo(tk){
  if (!mayLeaveSettings()) return;
  if (tk !== state.current) leaveChat();
  /* not for the page's own first chat: the owner may have the drawer open already */
  if (state.current) closeDrawer();
  closePage(); closeSettings();
  showChat(tk); loadPanel();
  if (!input.disabled) input.focus();
}

/* puts a chat in the middle */
function showChat(tk){
  const open = tk === state.current;
  state.current = tk;
  if (open && onScreen(tk) && isCurrent()) seen(tk);
  renderHeader(); renderBuffers();
  /* the open chat keeps its stream: a new one would miss what is sent meanwhile */
  if (open){ toBottom(); fillOlder(); } else openThread(tk);
}

const dropEmpty = () => log.querySelector(".empty")?.remove();

const STARTERS = ["What are you keeping an eye on for me?",
  "Remind me about something tomorrow morning", "What can you do?"];
function showEmpty(){
  if (finishedOf(state.current)) return;  /* nothing to start here */
  const box = make("div", "empty");
  box.append(make("h2", null, "What do you need?"));
  STARTERS.forEach((text) => {
    const b = make("button", "box", text); b.type = "button";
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
function addMsg(role, text, unsent){
  dropEmpty();
  const row = make("div", "msg " + role + (unsent ? " unsent" : ""));
  row.append(span("sr", role === "owner" ? "You: " : "Chief: "),
    make("div", role === "chief" ? "body md" : "body"));
  setBody(row, text); rowBox.appendChild(row); follow(); return row;
}

const GROUP_LINES = {new: "Message from the group chat",
  earlier: "Earlier group chat messages"};
/* the quiet line a direct message reads under: chief's own notice, or the sender's name */
const mailLine = (from, notice) =>
  notice ? "Notice from chief" : "Message from " + threadTitle(from);
/* a message the session read, from an inbound frame or a history row: what was typed
   here, or a quiet line that opens to what came from its squad's group chat, or from
   another session (`mail` is the sender, `notice` is chief's own, and `text` the body) */
function addOwner({text, group, mail, notice}){
  if (!group && !mail){ addMsg("owner", text); return; }
  dropEmpty();
  const row = mail ? details("msg group mail", mailLine(mail, notice))
    : details("msg group", GROUP_LINES[group]);
  row.raw = text;
  row.append(make("div", "group-text", mail ? text : groupText(text)));
  rowBox.appendChild(row); follow();
}

/* ---- completion ---- */
/* a list of completions over a text box, its first item lit. `find` reads the box:
   {matches, typed}, where `typed` leading characters of each match are written already.
   `pick` writes a match, and says whether that changed the box. The arrows move, Tab
   or a click picks and Escape hides; take() picks, and is false with nothing shown */
function completion(box, list, find, pick){
  let matches = [], sel = 0;
  const hide = () => {
    if (list.hidden) return;  /* another list over the same box may be the one shown */
    list.hidden = true; box.removeAttribute("aria-activedescendant");
  };
  const light = (at) => {
    sel = (at + matches.length) % matches.length;
    [...list.children].forEach((li, i) => {
      li.classList.toggle("sel", i === sel);
      li.setAttribute("aria-selected", String(i === sel));
    });
    box.setAttribute("aria-activedescendant", list.children[sel].id);
    list.children[sel].scrollIntoView({block: "nearest"});
  };
  const take = () => {
    if (list.hidden) return false;
    hide(); return pick(matches[sel]);
  };
  box.addEventListener("input", () => {
    const found = find(); matches = found.matches;
    if (!matches.length){ hide(); return; }
    list.replaceChildren(...matches.map((text, i) => {
      const li = make("li"); li.id = `${list.id}-${i}`; li.setAttribute("role", "option");
      li.append(span("hit", text.slice(0, found.typed)),
        span(null, text.slice(found.typed)));
      li.onmousedown = (e) => { e.preventDefault(); sel = i; take(); };
      return li;
    }));
    list.hidden = false; light(0);
  });
  box.addEventListener("blur", hide);
  box.addEventListener("keydown", (e) => {
    const act = {ArrowDown: () => light(sel + 1), ArrowUp: () => light(sel - 1),
      Tab: take, Escape: hide}[e.key];
    if (list.hidden || !act) return;
    e.preventDefault(); act();
  });
  return {take, hide};
}

const commandPop = completion(input, el("complete"), () => {
  const q = input.value, command = !state.group && q.startsWith("/") && !/\s/.test(q);
  return {matches: command ? state.commands.filter((c) => c.startsWith(q)) : [],
    typed: q.length};
}, (command) => {
  if (!completes(input.value, command)) return false;
  input.value = command + " "; fitInput(); input.focus();
  return true;
});

/* Alt+digit opens that chat, counting the rows shown from the top of the list */
document.addEventListener("keydown", (e) => {
  if (!document.querySelector("dialog[open]") && e.altKey && /^[1-9]$/.test(e.key)){
    const s = shownOrder()
      .filter((x) => !isFolded(squadOf(state.squads, x.thread)))[e.key - 1];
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

/* ---- theme: the moon morphs into the sun (both are four cubic segments) ---- */
const MOON = "M20.97 12.79C20.30 20.40 11.04 23.77 5.64 18.36C0.23 12.96 3.60 3.70 " +
  "11.21 3.03C9.15 5.79 9.44 9.66 11.89 12.11C14.34 14.56 18.21 14.85 21.00 12.79Z";
const SUN = "M16.98 12.44C16.61 16.67 11.47 18.54 8.46 15.53C5.46 12.53 7.33 7.39 " +
  "11.57 7.02C13.04 6.89 14.49 7.42 15.54 8.47C16.58 9.51 17.11 10.96 16.98 12.44Z";
function showTheme(){
  const dark = document.documentElement.dataset.theme === "dark", b = el("theme");
  b.querySelector(".orb").setAttribute("d", dark ? SUN : MOON);
  b.title = dark ? "Switch to light mode" : "Switch to dark mode";
  b.setAttribute("aria-label", b.title);
}
el("theme").onclick = () => {
  const root = document.documentElement;
  root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark"; showTheme();
  try { localStorage.setItem("theme", root.dataset.theme); }
  catch { /* storage blocked: the choice just won't persist */ }
};
showTheme();

/* ---- boot: deferred so every script part's top level has run ---- */
queueMicrotask(async () => {
  state.commands = await getJSON("/commands") || [];
  await loadSessions();
  const poll = () => { monitors(); posture(); };
  poll(); setInterval(poll, 10000);
  /* the relative times move on, and a renamed chat or a contacts edit shows */
  setInterval(loadSessions, 60000);
});
