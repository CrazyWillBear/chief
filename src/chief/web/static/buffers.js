
const CHANNEL_NAMES = {imessage: "iMessage", cli: "Terminal"};
const PIN_ICON = '<svg viewBox="0 0 20 20" aria-hidden="true"><path ' +
  'd="M7 3h6l-.5 5 2.5 3v1.5H5V11l2.5-3zM10 12.5V18"/></svg>';

/* rows are kept and updated in place: a replaced or moved one would lose its
   focus and cut its ripple off */
const rowOf = {};  /* thread -> its <li> */

function chatRow(thread){
  const li = make("li"), open = make("button", "box open"); open.type = "button";
  open.append(span("name"), span("when"), span("snippet"), span("sr"));
  open.onclick = () => switchTo(li.dataset.thread);
  const pin = make("button", "pin"); pin.type = "button";
  pin.innerHTML = PIN_ICON;
  pin.onclick = () => togglePin(li.dataset.thread);
  const x = make("button", "kill", "\u00d7"); x.type = "button";
  x.onclick = () => delBuf(li.dataset.thread);
  li.dataset.thread = thread; li.append(open, x, pin); return li;
}

function renderBuffers(){
  const rows = sidebarOrder(state.sessions).map((s) => {
    const li = rowOf[s.thread] ||= chatRow(s.thread), [open, x, pin] = li.children;
    const title = threadTitle(s.thread), here = s.thread === state.current;
    const snip = snippets[s.thread], isNew = unread.has(s.thread);
    const channel = s.channel === "web" ? "" : CHANNEL_NAMES[s.channel] || s.channel;
    const sub = [channel, snip && plainSnippet(snip)].filter(Boolean).join(": ");
    li.classList.toggle("unread", isNew); open.classList.toggle("on", here);
    if (here) open.setAttribute("aria-current", "true");
    else open.removeAttribute("aria-current");
    open.title = s.channel === "web" ? title : s.thread;
    [title, s.draft ? "" : ago(s.last, Date.now()), sub, isNew ? "New messages" : ""]
      .forEach((text, i) => { open.children[i].textContent = text; });
    x.hidden = !deletable(s) || !!s.draft; x.title = "Delete " + title;
    x.setAttribute("aria-label", x.title);
    li.classList.toggle("pinned", !!s.pinned);
    pin.hidden = !s.last;  /* no time yet: nothing stored for the server to pin */
    pin.title = (s.pinned ? "Unpin " : "Pin ") + title;
    pin.setAttribute("aria-label", pin.title);
    return li;
  });
  const list = el("buflist");
  [...list.children].filter((li) => !rows.includes(li)).forEach((li) => {
    li.remove(); delete rowOf[li.dataset.thread];
  });
  if (rows.some((li, i) => list.children[i] !== li)){
    const focused = document.activeElement;  /* moving its row would drop focus */
    list.replaceChildren(...rows);
    if (list.contains(focused)) focused.focus({preventScroll: true});
  }
}

async function togglePin(tk){
  const pinned = !sessionOf(tk)?.pinned;
  const reason = await postJSON("/pin", {thread: tk, pinned});
  if (reason) notice(`Not ${pinned ? "pinned" : "unpinned"}: ${reason}.`, "bad");
  else showPin(tk, pinned);
}
/* from this page's click, or the "pin" frame every open page gets */
function showPin(tk, pinned){
  const s = sessionOf(tk);
  if (!s){ loadSessions(); return; }
  s.pinned = pinned; renderBuffers();
}

async function delBuf(tk){
  if (!await ask(`Delete \u201c${threadTitle(tk)}\u201d?`,
    "Everything said in this chat is erased. This can't be undone.", "Delete")) return;
  const reason = await postJSON("/delete", {thread: tk});
  if (reason){ notice(`Not deleted: ${reason}.`, "bad"); return; }
  unread.delete(tk); delete ephemeral[tk]; delete pending[tk];
  state.sessions = state.sessions.filter((s) => s.thread !== tk);
  if (state.current === tk) switchTo("web:main");
  await loadSessions(); notice(`Deleted \u201c${threadTitle(tk)}\u201d.`);
}

async function loadSessions(){
  const rows = await getJSON("/sessions") || [...state.sessions];
  if (!rows.some((s) => s.thread === "web:main"))
    rows.push({thread: "web:main", channel: "web", model: null, count: 0});
  /* a new chat lives client-side until its first turn stores it */
  const here = sessionOf(state.current);
  if (here && deletable(here) && !rows.some((x) => x.thread === here.thread))
    rows.unshift(here);
  state.sessions = rows;
  if (state.current && sessionOf(state.current)){ renderHeader(); renderBuffers(); }
  else switchTo((rows.find((s) => s.channel === "web") || rows[0]).thread);
}

el("newbuf").onclick = () => {
  if (!sessionOf(DRAFT))
    state.sessions.unshift({thread: DRAFT, channel: "web", model: null, draft: true});
  switchTo(DRAFT);
};

/* the first message names a new chat; returns the thread it is sent to */
function nameDraft(text){
  const s = sessionOf(state.current); if (!s?.draft) return state.current;
  s.thread = chatKey(text, state.sessions.map((x) => x.thread));
  const li = rowOf[DRAFT]; delete rowOf[DRAFT];
  if (li){ li.dataset.thread = s.thread; rowOf[s.thread] = li; }
  s.draft = false; s.last = new Date().toISOString();
  switchTo(s.thread); return s.thread;
}

/* narrow screens: the sidebar is a drawer behind the top bar's menu button */
const closeDrawer = () => document.body.classList.remove("drawer");
el("menu").onclick = () => document.body.classList.add("drawer");
el("scrim").onclick = closeDrawer;
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
