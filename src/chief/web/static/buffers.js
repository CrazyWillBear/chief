
const CHANNEL_NAMES = {imessage: "iMessage", cli: "Terminal"};
const svgIcon = (shapes) =>
  `<svg viewBox="0 0 20 20" aria-hidden="true">${shapes}</svg>`;
const PIN_ICON =
  svgIcon('<path d="M7 3h6l-.5 5 2.5 3v1.5H5V11l2.5-3zM10 12.5V18"/>');
const MORE_ICON = svgIcon('<circle cx="4" cy="10" r="1.6"/>' +
  '<circle cx="10" cy="10" r="1.6"/><circle cx="16" cy="10" r="1.6"/>');
const PLUS_ICON = svgIcon('<path d="M10 4v12M4 10h12"/>');
const CROSS_ICON = svgIcon('<path d="M5 5l10 10M15 5L5 15"/>');
const PAUSE_ICON = svgIcon('<path d="M7 5v10M13 5v10"/>');
const CHECK_ICON = svgIcon('<path d="M4 10.5l4 4 8-9"/>');
const FOLD_ICON = svgIcon('<path d="M5 7.5l5 5 5-5"/>');

/* a small icon button on a row; the CSS shows it on hover or focus */
function rowButton(cls, icon, act){
  const b = make("button", "rowbtn magnet " + cls); b.type = "button";
  b.innerHTML = icon; b.onclick = act; return b;
}
const nameButton = (b, text) => { b.title = text; b.setAttribute("aria-label", text); };

/* rows are kept and updated in place: a replaced or moved one would lose its
   focus and cut its ripple off */
const rowOf = {};   /* thread -> its <li> */
const headOf = {};  /* squad name -> its header <li> */
const doneOf = {};  /* finished thread -> its <li> */

function chatRow(thread){
  const li = make("li"), open = make("button", "box open"); open.type = "button";
  /* a pinned chat's mark, which a touch screen shows in place of the pin button */
  const pinmark = span("pinmark"); pinmark.innerHTML = PIN_ICON;
  const check = span("check"); check.innerHTML = CHECK_ICON;
  open.append(makeIcon(), check, span("name"), pinmark, span("when"), span("sr"));
  open.onclick = () => switchTo(li.dataset.thread);
  const acts = make("div", "acts");
  acts.append(rowButton("kill", CROSS_ICON, () => delBuf(li.dataset.thread)),
    rowButton("pin", PIN_ICON, () => togglePin(li.dataset.thread)),
    rowButton("more", MORE_ICON,
      (e) => openRowMenu(li.dataset.thread, e.currentTarget)));
  li.dataset.thread = thread; li.append(open, acts); return li;
}

/* the squads folded down to their header, by key, as this browser left them */
const folded = readFolded();
function readFolded(){
  try { return new Set(JSON.parse(localStorage.getItem("folded")) || []); }
  catch { return new Set(); }  /* storage blocked, or not ours */
}
const isFolded = (squad) => !!squad && folded.has(squad.key);
function toggleFold(name){
  const {key} = state.squads.find((g) => g.name === name);
  if (!folded.delete(key)) folded.add(key);
  try { localStorage.setItem("folded", JSON.stringify([...folded])); }
  catch { /* storage blocked: the fold just won't persist */ }
  renderBuffers();
}

/* a squad's header: a button folds its chats away, its name opens the squad's page,
   then its new-session and delete-squad controls, which a touch screen has in a menu
   instead, then what a fold hides. The controls sit by the name, whose room they take
   when they show: an icon must not move from under the mouse */
function squadRow(name){
  const li = make("li", "squad"), acts = make("div", "acts");
  const open = make("button", "squad-name", name); open.type = "button";
  open.onclick = () => openPage(li.dataset.squad);
  const add = rowButton("add", PLUS_ICON, () => newInSquad(li.dataset.squad));
  const del = rowButton("kill", CROSS_ICON, () => deleteSquad(li.dataset.squad));
  nameButton(add, "New session in " + name); nameButton(del, "Delete squad " + name);
  const more = rowButton("more", MORE_ICON,
    () => openSquadMenu(li.dataset.squad, more));
  nameButton(more, "Squad actions for " + name);
  const fold = rowButton("fold", FOLD_ICON, () => toggleFold(li.dataset.squad));
  nameButton(fold, "Chats in " + name);
  acts.append(add, del, more);
  const stopped = span("squad-stopped"); stopped.innerHTML = PAUSE_ICON;
  stopped.append(span("label", "Stopped"));
  li.dataset.squad = name;
  li.append(fold, open, acts, span("icons"), span("rest"), stopped,
    span("dot"), span("sr"));
  return li;
}

/* whether a chat's own row is the open one; a squad that is open has its header marked */
const chatOpen = (tk) => tk === state.current && !covered() && !state.page;

/* the header's stopped mark and news in its group chat, as the squad's latest state says,
   and what a fold hides: its chats' statuses, news in them, and the chat on screen */
function squadHead(li, squad){
  const [fold, name, , icons, rest, stopped, dot, sr] = li.children, away = isFolded(squad);
  const chats = [squad.leader, ...squad.members];
  const open = state.page === squad.name;
  const news = (squad.unread && !(open && groupOnScreen()))
    || (away && chats.some((tk) => unread.has(tk)));
  const here = away && chats.some(chatOpen);
  markOpen(name, open); li.classList.toggle("unread", news);
  fold.setAttribute("aria-expanded", String(!away));
  dot.hidden = !news; li.classList.toggle("here", here || open);
  sr.textContent = [news ? "New messages" : "", here ? "Has the open chat" : ""]
    .filter(Boolean).join(". ");
  paintStack(icons, rest, away ? byUrgency(chats, statusOf) : []);
  stopped.hidden = !squad.stopped;
}

function renderRow(s, squad){
  const li = rowOf[s.thread] ||= chatRow(s.thread), [open, acts] = li.children;
  const [icon, check, name, , when, sr] = open.children;
  const [x, pin, more] = acts.children;
  const title = threadTitle(s.thread), here = chatOpen(s.thread);
  const isNew = unread.has(s.thread);
  const member = !!squad && squad.leader !== s.thread;
  const role = squad ? (member ? "Squad member" : "Squad leader") : "";
  const channel = s.channel === "web" ? "" : CHANNEL_NAMES[s.channel] || s.channel;
  li.classList.toggle("unread", isNew); markOpen(open, here);
  li.classList.toggle("shielded", !!s.shielded);
  check.hidden = !s.verified; check.dataset.words = s.verified ? "Verified" : "";
  li.classList.toggle("member", member);
  paintIcon(icon, s);
  name.textContent = title; name.title = s.channel === "web" ? title : s.thread;
  when.textContent = s.draft ? "" : ago(s.last, Date.now());
  sr.textContent = [channel, isNew ? "New messages" : "", role,
    s.shielded ? "Guarded" : "", s.verified ? "Verified" : ""].filter(Boolean).join(". ");
  x.hidden = !deletable(s) || !!s.draft; nameButton(x, "Delete " + title);
  /* a squad's members are not pinned on their own: their own pin waits for them */
  li.classList.toggle("pinned", !!s.pinned && !member);
  pin.hidden = !s.last || member;  /* no time yet: nothing stored for the server */
  nameButton(pin, (s.pinned ? "Unpin " : "Pin ") + title);
  more.hidden = !!s.draft; nameButton(more, "Move or guard " + title);
  return li;
}

/* the rows' order on screen: the owner's own, or the latest message first */
const shownOrder = () =>
  sidebarOrder(state.sessions, state.squads, state.view === "mine" ? state.order : []);

/* each browser keeps its own choice of the two; the order itself is the server's */
function setView(view){
  state.view = view; el(`view-${view}`).checked = true;
  try { localStorage.setItem("view", view); }
  catch { /* storage blocked: the choice just won't persist */ }
  renderBuffers();
}
try { if (localStorage.getItem("view") === "latest") state.view = "latest"; }
catch { /* storage blocked: My order */ }
el(`view-${state.view}`).checked = true;
["mine", "latest"].forEach((v) => { el(`view-${v}`).onchange = () => setView(v); });

/* from this page's move, or the "order" frame every open page gets. A move across the
   pinned edge also pins or unpins its chat, or its squad's leader */
function showOrder(order, key, pinned){
  rowChanges++; state.order = order;
  const lead = state.squads.find((g) => g.key === key)?.leader ?? key;
  if (pinned !== undefined && sessionOf(lead)) sessionOf(lead).pinned = pinned;
  renderBuffers();
}

function renderBuffers(){
  if (moving) return;  /* the rows hold still under a drag, which ends with this */
  const rows = [];
  let home;  /* the squad the row before was in */
  for (const s of shownOrder()){
    const squad = squadOf(state.squads, s.thread);
    if (squad && squad !== home){
      const head = headOf[squad.name] ||= squadRow(squad.name);
      squadHead(head, squad); rows.push(head);
    }
    home = squad;
    if (!isFolded(squad)) rows.push(renderRow(s, squad));
  }
  const list = el("buflist");
  [...list.children].filter((li) => !rows.includes(li)).forEach((li) => {
    li.remove();
    if (li.classList.contains("squad")) delete headOf[li.dataset.squad];
    else delete rowOf[li.dataset.thread];
  });
  placeRows(list, rows); renderFinished(); showTip(); paintMembers();
}

/* puts the rows in a list, touching it only when they changed */
function placeRows(list, rows){
  if (list.children.length === rows.length
    && rows.every((li, i) => list.children[i] === li)) return;
  const focused = document.activeElement;  /* moving its row would drop focus */
  list.replaceChildren(...rows);
  if (list.contains(focused)) focused.focus({preventScroll: true});
}

/* the finished sessions, folded away under the chats: each opens to be read */
function renderFinished(){
  const box = el("finished"), [summary, list] = box.children;
  box.hidden = !state.finished.length;
  summary.textContent = `Finished (${state.finished.length})`;
  placeRows(list, state.finished.map((f) => {
    const li = doneOf[f.thread] ||= finishedRow(f.thread), [open] = li.children;
    const here = chatOpen(f.thread);
    [threadTitle(f.thread), agoAt(f.at, Date.now()),
      f.squad + (f.shielded ? " \u00b7 guarded" : "")]
      .forEach((text, i) => { open.children[i].textContent = text; });
    li.classList.toggle("shielded", f.shielded);
    markOpen(open, here); return li;
  }));
}
function finishedRow(thread){
  const li = make("li"), open = make("button", "box open"); open.type = "button";
  open.append(span("name"), span("when"), span("snippet"));
  open.onclick = () => switchTo(thread);
  const more = rowButton("more", MORE_ICON, () => openRowMenu(thread, more));
  nameButton(more, "Guard or unguard");
  li.append(open, more); return li;
}

/* marks the row of the chat on screen */
function markOpen(open, here){
  open.classList.toggle("on", here);
  if (here) open.setAttribute("aria-current", "true");
  else open.removeAttribute("aria-current");
}

async function togglePin(tk){
  const pinned = !sessionOf(tk)?.pinned;
  const reason = await postJSON("/pin", {thread: tk, pinned});
  if (reason) notice(`Not ${pinned ? "pinned" : "unpinned"}: ${reason}.`, "bad");
  else showPin(tk, pinned);
}
/* from this page's click, or the "pin" frame every open page gets */
function showPin(tk, pinned){
  rowChanges++;
  const s = sessionOf(tk);
  if (!s){ loadSessions(); return; }
  s.pinned = pinned; renderBuffers();
}

/* a guarded chat can't be deleted, and only the owner clears or unguards it */
async function toggleShield(tk, shielded){
  const next = !shielded;
  const reason = await postJSON("/shield", {thread: tk, shielded: next});
  if (reason) notice(`Not ${next ? "guarded" : "unguarded"}: ${reason}.`, "bad");
  await loadSessions();
}

/* a watch on a deleted chat stays, and a text from it makes the chat anew */
const comesBack = (tk) => sessionOf(tk)?.channel === "imessage"
  ? "The texts on your phone stay. If chief still watches this chat, it comes back " +
    "empty when someone texts it." : "";

/* the server's refusal of a delete whose schedules are not the ones it was shown
   (SCHEDULES_CHANGED in chat_schedules.py): the owner is asked again, with the new ones */
const SCHEDULES_CHANGED = "the schedules changed since they were listed";

/* the schedules a delete of these chats would end, by kind: {wakes, commands}, and their
   ids by chat, which the delete sends back. A failed check is said and gives null:
   nothing is deleted on a guess */
async function endingSchedules(threads){
  if (!threads.length) return {wakes: "", commands: "", ids: {}};
  const query = threads.map((tk) => "thread=" + encodeURIComponent(tk)).join("&");
  const got = await getJSON("/delete?" + query);
  if (!got) notice("Couldn't read the schedules; nothing was deleted. Try again.", "bad");
  return got;
}

/* the question a delete asks about the chats' commands, for ask(): null when they have
   none. The wakes end either way, so the list names them as well */
function scheduleQuestion(got, threads){
  if (!got.commands) return null;
  const many = threads.length > 1;
  const lines = [`Delete scheduled commands from ${many ? "these sessions" : "this session"}?`,
    `${many ? "The chats are" : "The chat is"} deleted with Yes and with No.`];
  if (got.wakes) lines.push(`Schedules that ${many ? "wake them" : "wake it"} end either way.`);
  return {question: lines.join("\n"), list: [got.commands, got.wakes].filter(Boolean).join("\n")};
}

/* a verified chat's messages to others count as the owner's lead; only the owner sets it */
async function toggleVerify(tk, verified){
  const next = !verified;
  const reason = await postJSON("/verify", {thread: tk, verified: next});
  if (reason) notice(`Not ${next ? "verified" : "unverified"}: ${reason}.`, "bad");
  await loadSessions();
}

/* what a delete erases, and what becomes of the chat after it */
const deleteWords = (tk, wakes) => ["Everything said in this chat is erased. This can't be undone.",
  comesBack(tk), wakes].filter(Boolean).join("\n");
async function delBuf(tk){
  const home = squadOf(state.squads, tk);
  if (home?.leader === tk && home.members.length) return leaderOut(home, true, () => delBuf(tk));
  const got = await endingSchedules([tk]);
  if (!got) return;
  const schedules = scheduleQuestion(got, [tk]);
  const answer = await ask(`Delete \u201c${threadTitle(tk)}\u201d?`,
    deleteWords(tk, schedules ? "" : got.wakes), "Delete", schedules);
  if (answer) await eraseChat(tk, got.ids, answer === "keep");
}

/* the server deletes the chat, then the page drops it. Its commands end with it unless
   keepCommands; shown is the ids of the schedules the owner was asked about */
async function eraseChat(tk, shown, keepCommands){
  const reason = await postJSON("/delete",
    {thread: tk, keep_commands: keepCommands, schedules: shown});
  if (reason){
    notice(`Not deleted: ${reason}.`, "bad");
    await loadSessions();  /* it may be guarded since the last read */
    if (reason === SCHEDULES_CHANGED) await delBuf(tk);
    return;
  }
  forgetChat(tk); await loadSessions(); notice(`Deleted \u201c${threadTitle(tk)}\u201d.`);
}

/* the page's copy of a chat the server has deleted: its state and its row */
function forgetChat(tk){
  unread.delete(tk); delete ephemeral[tk]; delete pending[tk]; forgetStatus(tk);
  dropDraft(tk);
  state.sessions = state.sessions.filter((s) => s.thread !== tk);
  if (state.current === tk && !clUnsaved() && !pfUnsaved() && !agUnsaved()) switchTo("web:main");
}

/* one refresh at a time, so an older answer can't land after a newer one */
let sessionsLoad = Promise.resolve();
let rowChanges = 0;  /* pins and replies shown as they came, which a read may predate */
const loadSessions = () => sessionsLoad = sessionsLoad.then(fetchSessions, fetchSessions);

/* the chats and the squads; a failed fetch keeps what the sidebar showed */
async function fetchSessions(){
  const before = rowChanges;
  const [fetched, squads, order] = await Promise.all(
    ["/sessions", "/squads", "/order"].map(getJSON));
  if (before !== rowChanges) return fetchSessions();  /* this answer may be older */
  readStatuses(fetched || []);
  state.order = order ?? state.order;
  /* a renamed chat or a changed contacts file: the page's posts and answers name chats
     too, so every section repaints, and so do the permission groups */
  if (learnNames(fetched || [])){
    if (state.page){ pageSig = {}; refreshPage(); }
    if (state.settings) drawGroups();
  }
  if (squads){
    state.squads = squads.squads; state.models = squads.models;
    state.finished = squads.finished; state.problems = squads.problems;
    state.proxied = squads.proxied; state.outside = squads.outside;
    const open = state.page && state.squads.find((g) => g.key === state.pageKey);
    if (open && open.name !== state.page){  /* renamed: follow it */
      state.page = open.name; refreshPage();
    }
    /* the open squad was deleted: it goes, and the chat under it shows */
    if (state.page && !open){
      notice(`${state.page} was deleted.`); closePage(); fillOlder();
      if (onScreen(state.current) && isCurrent()) seen(state.current);
    }
  }
  const rows = fetched || [...state.sessions];
  if (!rows.some((s) => s.thread === "web:main"))
    rows.push({thread: "web:main", channel: "web", model: null, count: 0});
  /* a new chat lives client-side until its first turn stores it. Only the server's
     rows carry a count, so one of those missing here was deleted or finished */
  const here = sessionOf(state.current);
  if (here && here.count == null && !rows.some((x) => x.thread === here.thread))
    rows.unshift(here);
  state.sessions = rows;
  /* the server's read marks: news makes a chat unread, unless the owner is looking at it.
     The open chat's dot stays as it was until its history shows: resync() clears it */
  (fetched || []).forEach((s) => {
    if (!s.unread) unread.delete(s.thread);
    else if (!onScreen(s.thread)) unread.add(s.thread);
    else if (isCurrent()) seen(s.thread);
  });
  /* a chat gone from behind a page waits there: a switch would close the page */
  const squad = state.page && state.squads.find((g) => g.key === state.pageKey);
  if (squad && middleMoved(squad)){ leaveChat(); showMiddle(squad); }
  if (covered() || sessionOf(state.current) || finishedOf(state.current)){
    renderHeader(); renderBuffers(); loadPanel();
  }  /* Main for a chat that is gone; the newest web chat on first load */
  else switchTo(state.current ? "web:main"
    : (rows.find((s) => s.channel === "web") || rows[0]).thread);
}

/* the keys no new chat may have; a finished one's stays taken until it is deleted */
const takenThreads = () => [...state.sessions, ...state.finished].map((x) => x.thread);
const threadTaken = (tk) => takenThreads().includes(tk);

el("newbuf").onclick = () => {
  if (!sessionOf(DRAFT))
    state.sessions.unshift({thread: DRAFT, channel: "web", model: null, draft: true});
  switchTo(DRAFT); closeDrawer();  /* which a switch leaves open while the page loads */
};

/* the first message names a new chat; returns the thread it is sent to */
function nameDraft(text){
  const s = sessionOf(state.current); if (!s?.draft) return state.current;
  s.thread = chatKey(text, takenThreads());
  const li = rowOf[DRAFT]; delete rowOf[DRAFT];
  if (li){ li.dataset.thread = s.thread; rowOf[s.thread] = li; }
  s.draft = false; s.last = new Date().toISOString();
  switchTo(s.thread); return s.thread;
}

/* narrow screens: the sidebar is a drawer behind the top bar's menu button */
const closeDrawer = () => document.body.classList.remove("drawer");
el("menu").onclick = () => document.body.classList.add("drawer");
el("scrim").onclick = closeDrawer;
/* a dialog or menu open over the drawer takes its own Escape; a tip is neither */
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || !document.body.classList.contains("drawer")
    || document.querySelector("dialog[open], :popover-open:not(#tip)")) return;
  e.preventDefault(); closeDrawer();
});
