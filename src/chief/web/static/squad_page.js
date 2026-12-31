
/* The squad page: one squad's members, finished sessions, tasks, group chat and
   settings, shown in place of the chat. Every squad frame and each member's activity re-reads
   it, and a section repaints only when its data changed, so a draft or the focus
   survives a refresh. Every change goes through the squad routes, which refuse what
   the /squad command refuses. */

const POST_STEP = 50;  /* posts per read; "Show older posts" adds this many */
const spForm = {post: el("sp-post-form"), talk: el("sp-talk-form"),
  groups: el("sp-groups-form"), instructions: el("sp-instructions-form"),
  repo: el("sp-repo-form"), limit: el("sp-limit-form"), proxy: el("sp-proxy-form")};
let pageView = null;     /* the open squad as the server last read it */
let pageSig = {};        /* section -> the JSON it last painted */
let pagePosts = POST_STEP;
let pageOpens = 0;       /* opens and closes: a late save leaves a later page alone */
let pageTab = "posts";   /* the open tab: a live refresh leaves it as it is */
let pageFlight = false, pageDirty = false;  /* one read at a time; a change mid-read reads again */
let instructionSaves = 0;  /* a read from before a save must not bring the old text back */

/* shows one squad in place of the chat, blank and locked until that squad is read */
function openPage(name){
  if (state.page === name) return;
  closeDrawer(); closeSettings();
  state.page = name; state.pageKey = state.squads.find((g) => g.name === name)?.key;
  pageOpens++; pageView = null; pageSig = {}; pagePosts = POST_STEP;
  clearPage(); taskDialog.close(); showTab(pageTab);
  el("pane").classList.add("on-page"); el("squadpage").hidden = false;
  el("squadpage").scrollTop = 0;
  renderHeader(); renderBuffers(); refreshPage();
}

/* empties every section and locks the controls, so nothing of the last squad can show
   on, or be saved to, the next one */
function clearPage(){
  for (const id of ["sp-members", "sp-columns", "sp-posts", "sp-direct", "sp-cards",
    "sp-paused", "sp-groups"])
    el(id).replaceChildren();
  el("sp-stop").textContent = "Stop"; el("sp-stop").removeAttribute("aria-label");
  for (const box of [el("sp-waiting"), el("sp-cards"), el("sp-finished"), el("sp-paused"),
    el("sp-older"), el("sp-direct-older"), el("sp-direct-empty"), el("sp-instructions-problem"),
    el("sp-instructions-outside"), el("sp-groups-problem"), el("sp-outside-spend"),
    el("sp-mail-waiting"), spForm.proxy])
    box.hidden = true;
  for (const from of [el("sp-groups-follow"), el("sp-groups-pick")]) from.defaultChecked = false;
  Object.values(spForm).forEach((f) => f.reset());
  setSettings("", "", "", true, "");  /* after the reset: a draft holds its box's default */
  lockPage(true);
}

function lockPage(locked){
  const fields = Object.values(spForm).flatMap((f) => [...f.elements]);
  for (const c of [el("sp-stop"), el("sp-newtask"), ...fields]) c.disabled = locked;
}

/* the values the settings forms show until the owner types, and go back to on a reset */
function setSettings(repo, landing, limit, talk, instructions){
  el("sp-talk").defaultChecked = talk;
  el("sp-tab-posts").hidden = !talk;  /* no group chat, so no tab for it */
  /* a draft keeps the text it was started from, which its save must name; the default is
     as the server sent it, but the value never holds a \r */
  const box = el("sp-instructions");
  if (box.value === box.defaultValue.replace(/\r\n?/g, "\n"))
    box.value = box.defaultValue = instructions;
  el("sp-repo").defaultValue = repo;
  el("sp-landing").defaultValue = landing;
  el("sp-limit").defaultValue = limit;
}

const pickLabel = (g) => g.missing ? `${g.name} (no longer exists)` : g.name;
/* one box per usable permission group, ticked where chosen. A chosen one that no longer
   exists is marked, and it refuses a new member until unticked */
function tickGroups(box, groups){
  checks(box, "group", groups.map((g) => [g.name, pickLabel(g)]),
    groups.filter((g) => g.chosen).map((g) => g.name));
}
/* what the boxes and the radio buttons go back to on a reset: the groups as saved */
function keepGroups(names){
  for (const box of el("sp-groups").querySelectorAll("input"))
    box.defaultChecked = names.includes(box.value);
  el("sp-groups-follow").defaultChecked = !names.length;
  el("sp-groups-pick").defaultChecked = !!names.length;
}
/* a squad with no groups of its own follows the default, which is named */
function paintGroups(groups, defaults){
  const own = groups.filter((g) => g.chosen);
  tickGroups(el("sp-groups"), groups); keepGroups(own.map((g) => g.name));
  el(own.length ? "sp-groups-pick" : "sp-groups-follow").checked = true;
  el("sp-groups-default").textContent =
    `Follows the default (${defaults.map(pickLabel).join(", ")})`;
  const problem = el("sp-groups-problem");
  problem.hidden = !(own.length ? own : defaults).some((g) => g.missing);
  problem.textContent = own.length
    ? "New members are refused until you untick what no longer exists, or restore it."
    : "New members are refused until you fix the default in Settings, under Permission "
      + "groups, or pick groups for this squad.";
}

/* back to the chat in view: the page and its dialog go (switchTo redraws the chrome) */
function closePage(){
  if (!state.page) return;
  state.page = null; pageOpens++; pageView = null; taskDialog.close();
  el("sp-stop").hidden = true;
  el("pane").classList.remove("on-page"); el("squadpage").hidden = true;
}

/* the top bar while the page is open: the squad, and who leads it */
function pageHeader(){
  const squad = state.squads.find((g) => g.name === state.page);
  el("title").textContent = "Squad " + state.page; el("title").title = "";
  document.title = "Squad " + state.page + " \u2013 Chief";
  el("model").textContent = squad
    ? ["Led by " + threadTitle(squad.leader), pageView && spendLine(pageView)]
      .filter(Boolean).join(" \u00b7 ") : "";
  el("policy-btn").hidden = true;
  el("sp-stop").hidden = false;
}

/* a dollar amount as the page shows it */
const money = (n) => `$${n.toFixed(2)}`;

/* "Stopped · Spent $1.00 of $5.00 limit": the header's words about the spend */
function spendLine(view){
  return [view.stopped && "Stopped", `Spent ${money(view.spent)}`
    + (view.limit == null ? "" : ` of ${money(view.limit)} limit`)
    + (view.uncosted ? ", with some runs not costed" : "")].filter(Boolean).join(" \u00b7 ");
}

/* what chats with others cost, apart from the limit: its own line, shown when there is any */
function paintOutside(view){
  const line = el("sp-outside-spend");
  line.textContent = `Chats with others, outside the limit: ${money(view.outside_spent)}`
    + (view.outside_uncosted ? ", with some runs not costed" : "");
  line.hidden = !(view.outside || view.outside_spent || view.outside_uncosted);
}

/* whose mail the leader's wake limit holds back, named: it is read once the limit lifts */
function paintMailWaiting(view){
  const line = el("sp-mail-waiting");
  line.textContent = `Mail waiting from ${view.mail_waiting.join(", ")}, `
    + "read once the hourly wake limit lifts";
  line.hidden = !view.mail_waiting.length;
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
      const name = state.page, before = rowChanges, saves = instructionSaves;
      const view = await getJSON(
        `/squads/page?squad=${encodeURIComponent(name)}&posts=${pagePosts}`);
      if (state.page !== name) continue;
      if (before !== rowChanges) pageDirty = true;  /* its statuses may be older */
      else if (view) readStatuses(view.members);
      if (view && saves !== instructionSaves)
        view.instructions = el("sp-instructions").defaultValue;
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
  paintWaiting(view);
  paintOutside(view);
  paintMailWaiting(view);
  if (sectionChanged("finished", view.finished)) paintFinished(view.finished);
  if (sectionChanged("tasks", view.tasks)) paintTasks(view.tasks);
  if (sectionChanged("direct", [view.direct, view.direct_older])) paintDirect(view);
  const names = view.members.map((m) => m.name);
  if (sectionChanged("posts", [view.posts, numbers, view.older, names]))
    paintPosts(view, numbers);
  showWakes();
  setSettings(view.repo || "", view.landing || "",
    view.limit == null ? "" : String(view.limit), view.members_talk, view.instructions);
  const problem = el("sp-instructions-problem");  /* why the file is not read, if it is not */
  problem.textContent = view.instructions_problem || "";
  problem.hidden = !view.instructions_problem;
  el("sp-instructions-outside").hidden = !view.outside;
  showTab(pageTab);
  if (sectionChanged("proxy", [view.leader, view.proxy])) fillPageProxy(view.leader);
  if (sectionChanged("groups", [view.permission_groups, view.default_groups]))
    paintGroups(view.permission_groups, view.default_groups);
  lockPage(false); renderBuffers();  /* the statuses, here and in the sidebar */
}

/* the members, each with the status its sidebar row has: one copy, so they agree */
function paintMembers(){
  if (!pageView) return;
  const rows = pageView.members.map(({thread, name, role}) =>
    ({thread, name: chatNames.get(thread) ?? name, role, words: statusLine(statusOf[thread])}));
  if (sectionChanged("members", rows)) setItems(el("sp-members"), rows.map(memberRow));
}

function paintHead(view){
  renderHeader();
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
  open.title = chatNames.has(m.thread) ? m.thread : "";  /* the id, behind its label */
  open.onclick = () => switchTo(m.thread);
  li.append(open, span("sp-role", m.role === "leader" ? "Leader" : "Member"),
    span("sp-state", m.words));
  return li;
}

/* what waits on the owner, first on the page: the pairs the loop guard paused, and the
   cards that wait on an answer. Hidden when nothing waits */
function paintWaiting({paused, cards}){
  el("sp-waiting").hidden = !paused.length && !cards.length;
  if (sectionChanged("paused", paused)) paintPaused(paused);
  if (sectionChanged("cards", cards)) paintCards(cards);
}

/* each card is the chat's own card, answered here; "Open" goes to the chat it shows in.
   A card still listed keeps its element, so a note typed on it survives a new card */
function paintCards(cards){
  const box = el("sp-cards");
  box.hidden = !cards.length;
  for (const li of [...box.children]){
    const frame = cards.find((c) => String(c.id) === li.dataset.id);
    if (!frame || JSON.stringify(frame) !== li.dataset.sig) li.remove();
  }
  for (const frame of cards){
    if (box.querySelector(`[data-id="${frame.id}"]`)) continue;
    const li = cardRow(frame); box.append(li);
    fitCard(li.querySelector(".approval"));
  }
}

function cardRow(frame){
  const li = make("li"), open = make("button", "link", "Open " + threadTitle(frame.thread));
  li.dataset.id = frame.id; li.dataset.sig = JSON.stringify(frame);
  open.type = "button"; open.onclick = () => switchTo(frame.thread);
  li.append(approvalCard(frame), open);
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

/* shows one tab's panel and marks its tab. The open tab is kept across a live refresh;
   where that one is hidden, the next shows in its place */
function showTab(name){
  pageTab = name;
  const shown = el("sp-tab-" + name).hidden ? "direct" : name;
  for (const tab of el("sp-tabs").children){
    const on = tab.dataset.tab === shown;
    tab.setAttribute("aria-selected", on); tab.tabIndex = on ? 0 : -1;
    el("sp-panel-" + tab.dataset.tab).hidden = !on;
  }
}

el("sp-tabs").onclick = (e) => {
  const tab = e.target.closest("[data-tab]");
  if (tab) showTab(tab.dataset.tab);
};
/* arrow keys and Home/End move between the tabs, as the ARIA tabs pattern expects */
el("sp-tabs").onkeydown = (e) => {
  const tabs = [...el("sp-tabs").children].filter((t) => !t.hidden);
  const at = tabs.findIndex((t) => t.getAttribute("aria-selected") === "true");
  const to = {ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: tabs.length - 1}[e.key];
  if (to === undefined) return;
  e.preventDefault();
  const tab = tabs[(to + tabs.length) % tabs.length];
  showTab(tab.dataset.tab); tab.focus();
};

/* the owner's direct log, oldest first; an empty log says so */
function paintDirect(view){
  setItems(el("sp-direct"), view.direct.map(directItem));
  el("sp-direct-empty").hidden = view.direct.length > 0;
  el("sp-direct-older").hidden = !view.direct_older;
}

/* one send the owner's log keeps: who sent it, when, who got each copy, and its text */
function directItem(d){
  const li = make("li", "post"), body = make("div", "md");
  const addressed = [["to", d.to], ["cc", d.cc], ["bcc", d.bcc]]
    .filter(([, threads]) => threads.length)
    .map(([label, threads]) => `${label} ${threads.map(threadTitle).join(", ")}`);
  li.append(make("p", "meta",
    `${threadTitle(d.from)}, ${agoText(d.at)}, ${addressed.join("; ")}`), body);
  setMarkdown(body, d.text);
  return li;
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
   resets the fields that still hold what was sent and reads the squad again. onSaved runs
   just before that reset. True when it saved and the page stayed open */
async function savePage(form, path, body, onSaved){
  const open = pageOpens, sent = [...form.elements].map((f) => [f, f.value]);
  const reason = await postJSON(path, body, notice);
  if (reason){ notice(reason, "bad"); return false; }
  if (open !== pageOpens) return false;
  onSaved?.();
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
/* reads POST_STEP more of the newest rows, for the posts and the direct log alike */
function showOlder(){ pagePosts += POST_STEP; refreshPage(); }
el("sp-older").onclick = showOlder;
el("sp-direct-older").onclick = showOlder;
spForm.post.onsubmit = (e) => {
  e.preventDefault();
  savePage(spForm.post, "/squads/post", {squad: state.page, text: el("sp-post").value});
};
/* a switch saves as it is flipped, and a refusal flips it back */
spForm.talk.onchange = async () => {
  const box = el("sp-talk"), talk = box.checked, open = pageOpens;
  const saved = await savePage(spForm.talk, "/squads/members-talk",
    {squad: state.page, talk});
  if (!saved && open === pageOpens) box.checked = !talk;
};
/* the groups are saved as a whole, none when the squad follows the default; the form then
   keeps what was saved, since the save's reset would otherwise undo it */
spForm.groups.onsubmit = (e) => {
  e.preventDefault();
  const picks = el("sp-groups-pick").checked;
  const groups = picks
    ? [...el("sp-groups").querySelectorAll("input:checked")].map((box) => box.value) : [];
  if (picks && !groups.length)
    return notice("Tick at least one group, or let the squad follow the default.", "bad");
  savePage(spForm.groups, "/squads/permission-groups", {squad: state.page, groups},
    () => keepGroups(groups));
};
spForm.instructions.onsubmit = (e) => {
  e.preventDefault();
  const box = el("sp-instructions"), text = box.value;
  savePage(spForm.instructions, "/squads/instructions",
    {squad: state.page, text, before: box.defaultValue},
    () => { box.defaultValue = text; instructionSaves++; });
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
