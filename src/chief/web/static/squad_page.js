
/* The squad page: one squad's members, finished sessions, tasks, group chat and
   settings, shown in place of the chat. Every squad frame and each member's activity re-reads
   it, and a section repaints only when its data changed, so a draft or the focus
   survives a refresh. Every change goes through the squad routes, which refuse what
   the /squad command refuses. */

const POST_STEP = 50;  /* posts per read; "Show older posts" adds this many */
const spForm = {post: el("sp-post-form"), repo: el("sp-repo-form"),
  limit: el("sp-limit-form"), proxy: el("sp-proxy-form")};
let pageView = null;     /* the open squad as the server last read it */
let pageSig = {};        /* section -> the JSON it last painted */
let pagePosts = POST_STEP;
let pageOpens = 0;       /* opens and closes: a late save leaves a later page alone */
let pageFlight = false, pageDirty = false;  /* one read at a time; a change mid-read reads again */

/* shows one squad in place of the chat, blank and locked until that squad is read */
function openPage(name){
  if (state.page === name) return;
  closeDrawer();
  state.page = name; state.pageKey = state.squads.find((g) => g.name === name)?.key;
  pageOpens++; pageView = null; pageSig = {}; pagePosts = POST_STEP;
  clearPage(); taskDialog.close();
  el("pane").classList.add("on-page"); el("squadpage").hidden = false;
  el("squadpage").scrollTop = 0;
  renderHeader(); renderBuffers(); refreshPage();
}

/* empties every section and locks the controls, so nothing of the last squad can show
   on, or be saved to, the next one */
function clearPage(){
  for (const id of ["sp-spend", "sp-members", "sp-columns", "sp-posts"])
    el(id).replaceChildren();
  el("sp-stop").textContent = "Stop"; el("sp-stop").removeAttribute("aria-label");
  for (const box of [el("sp-finished"), el("sp-paused"), el("sp-older"), spForm.proxy])
    box.hidden = true;
  setSettings("", "", "");  /* before the reset, which goes back to these */
  Object.values(spForm).forEach((f) => f.reset());
  lockPage(true);
}

function lockPage(locked){
  const fields = Object.values(spForm).flatMap((f) => [...f.elements]);
  for (const c of [el("sp-stop"), el("sp-newtask"), ...fields]) c.disabled = locked;
}

/* the values the settings forms show until the owner types, and go back to on a reset */
function setSettings(repo, landing, limit){
  el("sp-repo").defaultValue = repo;
  el("sp-landing").defaultValue = landing;
  el("sp-limit").defaultValue = limit;
}

/* back to the chat in view: the page and its dialog go (switchTo redraws the chrome) */
function closePage(){
  if (!state.page) return;
  state.page = null; pageOpens++; pageView = null; taskDialog.close();
  el("pane").classList.remove("on-page"); el("squadpage").hidden = true;
}

/* the top bar while the page is open: the squad, and who leads it */
function pageHeader(){
  const squad = state.squads.find((g) => g.name === state.page);
  el("title").textContent = "Squad " + state.page;
  document.title = "Squad " + state.page + " \u2013 Chief";
  el("model").textContent = squad ? "Led by " + threadTitle(squad.leader) : "";
  el("policy-btn").hidden = true;
}

/* re-reads the open squad. A call while a read runs makes the read go once more, so
   the newest answer is always painted; a read for a squad the owner has left is dropped */
async function refreshPage(thread){
  if (!state.page) return;
  if (thread && pageView && !pageView.members.some((m) => m.thread === thread)) return;
  if (pageFlight){ pageDirty = true; return; }
  pageFlight = true;
  try {
    do {
      pageDirty = false;
      const name = state.page, before = rowChanges;
      const view = await getJSON(
        `/squads/page?squad=${encodeURIComponent(name)}&posts=${pagePosts}`);
      if (state.page !== name) continue;
      if (before !== rowChanges) pageDirty = true;  /* its statuses may be older */
      else if (view) readStatuses(view.members);
      if (view) paintPage(view);
      else if (!pageView)
        notice("Couldn\u2019t load this squad. Close and reopen it to try again.", "bad");
    } while (pageDirty && state.page);
  } finally { pageFlight = false; }
}

/* true when a section's data changed since it last painted; records what it paints */
function sectionChanged(section, data){
  const now = JSON.stringify(data);
  if (pageSig[section] === now) return false;
  pageSig[section] = now; return true;
}

function paintPage(view){
  pageView = view;
  const numbers = view.tasks.map((t) => t.number);
  if (sectionChanged("head",
    [view.name, view.stopped, view.spent, view.limit, view.uncosted])) paintHead(view);
  if (sectionChanged("paused", view.paused)) paintPaused(view.paused);
  if (sectionChanged("finished", view.finished)) paintFinished(view.finished);
  if (sectionChanged("tasks", view.tasks)) paintTasks(view.tasks);
  const names = view.members.map((m) => m.name);
  if (sectionChanged("posts", [view.posts, numbers, view.older, names]))
    paintPosts(view, numbers);
  showWakes();
  setSettings(view.repo || "", view.landing || "",
    view.limit == null ? "" : String(view.limit));
  if (sectionChanged("proxy", [view.leader, view.proxy])) fillPageProxy(view.leader);
  lockPage(false); renderBuffers();  /* the statuses, here and in the sidebar */
}

/* the members, each with the status its sidebar row has: one copy, so they agree */
function paintMembers(){
  if (!pageView) return;
  const rows = pageView.members.map(({thread, name, role}) =>
    ({thread, name, role, words: statusLine(statusOf[thread])}));
  if (sectionChanged("members", rows)) setItems(el("sp-members"), rows.map(memberRow));
}

function paintHead(view){
  const money = (n) => `$${n.toFixed(2)}`;
  el("sp-spend").textContent = (view.stopped ? "Stopped. " : "") + `Spent ${money(view.spent)}`
    + (view.limit == null ? "" : ` of ${money(view.limit)} limit`)
    + (view.uncosted ? ", with some runs not costed" : "");
  el("sp-stop").textContent = view.stopped ? "Resume" : "Stop";
  el("sp-stop").setAttribute("aria-label", (view.stopped ? "Resume " : "Stop ") + view.name);
}

/* replaces a list's items; focus stays on the item that had it when it survives */
function setItems(box, items){
  const key = box.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  box.replaceChildren(...items);
  if (key) box.querySelector(`[data-key="${CSS.escape(key)}"]`)?.focus();
}

function memberRow(m){
  const li = make("li"), open = make("button", "link", m.name);
  open.type = "button"; open.dataset.key = m.thread;
  open.onclick = () => switchTo(m.thread);
  li.append(open, span("sp-role", m.role === "leader" ? "Leader" : "Member"),
    span("sp-state", m.words));
  return li;
}

/* each pair of this squad's sessions that the loop guard paused, with its resume */
function paintPaused(pairs){
  el("sp-paused").hidden = !pairs.length;
  setItems(el("sp-paused"), pairs.map(([a, b]) => {
    const li = make("li"), go = make("button", "link", "Resume");
    go.type = "button"; go.dataset.key = `${a}|${b}`;
    go.onclick = () => sendSquad("/squads/resume-pair", {a, b});
    li.append(span("sp-state", `${threadTitle(a)} and ${threadTitle(b)} are paused`), go);
    return li;
  }));
}

function paintFinished(threads){
  const box = el("sp-finished"), [summary, list] = box.children;
  box.hidden = !threads.length;
  summary.textContent = `Finished (${threads.length})`;
  setItems(list, threads.map((tk) => {
    const li = make("li"), open = make("button", "link", threadTitle(tk));
    open.type = "button"; open.dataset.key = tk;
    open.onclick = () => switchTo(tk);
    li.append(open); return li;
  }));
}

/* a page form's save: the reply's text is shown. A refusal keeps what was typed; a save
   resets the fields that still hold what was sent and reads the squad again. True when
   it saved and the page stayed open */
async function savePage(form, path, body){
  const open = pageOpens, sent = [...form.elements].map((f) => [f, f.value]);
  const reason = await postJSON(path, body, notice);
  if (reason){ notice(reason, "bad"); return false; }
  if (open !== pageOpens) return false;
  const typed = sent.filter(([f, value]) => f.value !== value).map(([f]) => f);
  typed.forEach((f) => f.setAttribute("form", ""));  /* in no form, so the reset skips it */
  form.reset();
  typed.forEach((f) => f.removeAttribute("form"));
  refreshPage();
  return true;
}

/* fills the leader's proxy select. A read that fails is forgotten, so the page's next
   read makes it again; a read overtaken by a newer one (or a closed page) changes nothing */
async function fillPageProxy(leader){
  const open = pageOpens, sig = pageSig.proxy;
  const wanted = () => open === pageOpens && pageSig.proxy === sig;
  if (!await fillProxy(leader, el("sp-proxy"), spForm.proxy, wanted) && wanted())
    delete pageSig.proxy;
}

el("sp-stop").onclick = () => {
  const v = pageView;
  if (v) sendSquad(v.stopped ? "/squads/resume" : "/squads/stop", {squad: v.name});
};
offerNames(el("sp-post"));
el("sp-older").onclick = () => { pagePosts += POST_STEP; refreshPage(); };
spForm.post.onsubmit = (e) => {
  e.preventDefault();
  savePage(spForm.post, "/squads/post", {squad: state.page, text: el("sp-post").value});
};
spForm.repo.onsubmit = (e) => {
  e.preventDefault();
  savePage(spForm.repo, "/squads/repo", {squad: state.page, path: el("sp-repo").value,
    landing: el("sp-landing").value});
};
spForm.limit.onsubmit = (e) => {
  e.preventDefault();
  savePage(spForm.limit, "/squads/limit", {squad: state.page, limit: el("sp-limit").value});
};
spForm.proxy.onsubmit = async (e) => {
  e.preventDefault();
  const leader = pageView.leader;  /* the form shows only once a read has landed */
  if (await savePage(spForm.proxy, "/proxy", {thread: leader, proxy: el("sp-proxy").value}))
    fillPageProxy(leader);
};
