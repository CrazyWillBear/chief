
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
const FOLD_ICON = svgIcon('<path d="M5 7.5l5 5 5-5"/>');
const BUBBLE_ICON = svgIcon('<path d="M4 4h12v9H9l-4 3.5V13H4z"/>');
const TERMINAL_ICON = svgIcon('<path d="M4 6l4 4-4 4M10 14h6"/>');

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

function chatRow({thread, channel}){
  const li = make("li"), open = make("button", "box open"); open.type = "button";
  const chan = span("chan");  /* .sr says it in words */
  if (channel !== "web")
    chan.innerHTML = channel === "cli" ? TERMINAL_ICON : BUBBLE_ICON;
  /* a pinned chat's mark, which a touch screen shows in place of the pin button */
  const pinmark = span("pinmark"); pinmark.innerHTML = PIN_ICON;
  open.append(chan, span("name"), pinmark, span("status"), span("when"), span("sr"));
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

/* a squad's header: a button folds its chats away, its name opens the squad's page, a
   badge counts the cards waiting on the owner, then what a fold hides, and its new-session
   and delete-squad controls, which a touch screen has in a menu instead */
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
  li.append(fold, open, span("squad-badge"), stopped,
    span("dot"), span("sr"), acts);
  return li;
}

/* the header's badge and stopped mark, as the squad's latest state says, and what a fold
   hides: news in its chats, and the chat on screen */
function squadHead(li, squad){
  const [fold, , badge, stopped, dot, sr] = li.children, away = isFolded(squad);
  const chats = [squad.leader, ...squad.members];
  const news = away && chats.some((tk) => unread.has(tk));
  const here = away && !state.page && chats.includes(state.current);
  fold.setAttribute("aria-expanded", String(!away));
  dot.hidden = !news; li.classList.toggle("here", here);
  sr.textContent = [news ? "New messages" : "", here ? "Has the open chat" : ""]
    .filter(Boolean).join(". ");
  badge.hidden = !squad.waiting;
  badge.replaceChildren(String(squad.waiting), span("label", " waiting on you"));
  stopped.hidden = !squad.stopped;
}

function renderRow(s, squad){
  const li = rowOf[s.thread] ||= chatRow(s), [open, acts] = li.children;
  const [, name, , mark, when, sr] = open.children;
  const [x, pin, more] = acts.children;
  const title = threadTitle(s.thread), here = s.thread === state.current && !state.page;
  const isNew = unread.has(s.thread);
  const member = !!squad && squad.leader !== s.thread;
  const role = squad ? (member ? "Squad member" : "Squad leader") : "";
  const channel = s.channel === "web" ? "" : CHANNEL_NAMES[s.channel] || s.channel;
  li.classList.toggle("unread", isNew); markOpen(open, here);
  li.classList.toggle("shielded", !!s.shielded);
  li.classList.toggle("member", member); li.draggable = !s.draft;
  open.title = s.channel === "web" ? title : s.thread;
  name.textContent = title;
  when.textContent = s.draft ? "" : ago(s.last, Date.now());
  paintStatus(mark, statusOf[s.thread]);
  sr.textContent = [channel, isNew ? "New messages" : "", role,
    s.shielded ? "Guarded" : ""].filter(Boolean).join(". ");
  x.hidden = !deletable(s) || !!s.draft; nameButton(x, "Delete " + title);
  /* a squad's members are not pinned on their own: their own pin waits for them */
  li.classList.toggle("pinned", !!s.pinned && !member);
  pin.hidden = !s.last || member;  /* no time yet: nothing stored for the server */
  nameButton(pin, (s.pinned ? "Unpin " : "Pin ") + title);
  more.hidden = !!s.draft; nameButton(more, "Move or guard " + title);
  return li;
}

/* each chat's status and reason: the server's for every row, then each frame's. A
   working chat is shown a second after its frame, so a short turn never flashes it */
const statusOf = {}, workingTimers = {};
const STATUS_LABELS = {needs_you: "Needs you", error: "Error", working: "Working",
  stopped: "Stopped", waiting: "Waiting"};
function paintStatus(mark, st){
  const shown = st && st.status !== "idle" ? st : null;
  mark.hidden = !shown; mark.dataset.status = shown ? shown.status : "";
  mark.textContent = shown ? STATUS_LABELS[shown.status] : "";
  mark.title = shown ? shown.reason : "";
}
function setStatus(thread, st){
  rowChanges++;  /* a /sessions answer already in flight may predate this */
  clearTimeout(workingTimers[thread]); delete workingTimers[thread];
  const show = () => { statusOf[thread] = st; renderBuffers(); };
  if (st.status === "working") workingTimers[thread] = setTimeout(show, 1000);
  else show();
}

function renderBuffers(){
  const rows = [];
  let home;  /* the squad the row before was in */
  for (const s of sidebarOrder(state.sessions, state.squads)){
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
  placeRows(list, rows); renderFinished();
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
    const here = f.thread === state.current && !state.page;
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

/* a monitor aimed at a deleted chat stays, and its next wake makes the chat anew */
const comesBack = (tk) => sessionOf(tk)?.channel === "imessage"
  ? " The texts on your phone stay. If chief still watches this chat or has a " +
    "schedule for it, it comes back empty when someone texts it or the schedule runs." : "";

async function delBuf(tk){
  const home = squadOf(state.squads, tk);
  if (home?.leader === tk && home.members.length) return leaderOut(home, true);
  if (!await ask(`Delete \u201c${threadTitle(tk)}\u201d?`,
    "Everything said in this chat is erased. This can't be undone." + comesBack(tk),
    "Delete")) return;
  await eraseChat(tk);
}

/* the server deletes the chat, then the page drops it; false when refused */
async function eraseChat(tk){
  const reason = await postJSON("/delete", {thread: tk});
  if (reason){
    notice(`Not deleted: ${reason}.`, "bad");
    await loadSessions(); return false;  /* it may be guarded since the last read */
  }
  forgetChat(tk); await loadSessions(); notice(`Deleted \u201c${threadTitle(tk)}\u201d.`);
  return true;
}

/* the page's copy of a chat the server has deleted: its state and its row */
function forgetChat(tk){
  unread.delete(tk); delete ephemeral[tk]; delete pending[tk]; delete statusOf[tk];
  state.sessions = state.sessions.filter((s) => s.thread !== tk);
  if (state.current === tk) switchTo("web:main");
}

/* one refresh at a time, so an older answer can't land after a newer one */
let sessionsLoad = Promise.resolve();
let rowChanges = 0;  /* pins and replies shown as they came, which a read may predate */
const loadSessions = () => sessionsLoad = sessionsLoad.then(fetchSessions, fetchSessions);

/* the chats and the squads; a failed fetch keeps what the sidebar showed */
async function fetchSessions(){
  const before = rowChanges;
  const [fetched, squads] = await Promise.all([getJSON("/sessions"), getJSON("/squads")]);
  if (before !== rowChanges) return fetchSessions();  /* this answer may be older */
  for (const r of fetched) statusOf[r.thread] = {status: r.status, reason: r.reason};
  if (squads){
    state.squads = squads.squads; state.models = squads.models;
    state.finished = squads.finished;
    const open = state.page && state.squads.find((g) => g.key === state.pageKey);
    if (open && open.name !== state.page){  /* renamed: follow it */
      state.page = open.name; refreshPage();
    }
    /* a squad deleted under the open page: its page goes, and the chat shows */
    if (state.page && !open){
      notice(`${state.page} was deleted.`); closePage(); unread.delete(state.current);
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
  /* a chat gone from behind a squad page waits there: a switch would close the page */
  if (state.page || sessionOf(state.current) || finishedOf(state.current)){
    renderHeader(); renderBuffers();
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
/* a dialog or menu open over the drawer takes its own Escape */
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !document.querySelector("dialog[open], :popover-open"))
    closeDrawer();
});
