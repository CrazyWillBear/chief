/* The open squad. Its group chat is in the middle, or its leader's own chat where the
   members can't talk to each other; what waits on the owner is above that, and its tasks,
   members, direct messages and settings are in the side panel. Every squad frame and each
   member's activity re-reads it, and a section repaints only when its data changed, so a
   draft or the focus survives a refresh. Every change goes through the squad routes,
   which refuse what the /squad command refuses. */

const POST_STEP = 50;  /* posts per read; each step further up adds this many */
const spForm = {talk: el("sp-talk-form"),
  groups: el("sp-groups-form"), instructions: el("sp-instructions-form"),
  repo: el("sp-repo-form"), limit: el("sp-limit-form"), proxy: el("sp-proxy-form")};
let pageView = null;     /* the open squad as the server last read it */
let pageSig = {};        /* section -> the JSON it last painted */
let pagePosts = POST_STEP;
let pageOpens = 0;       /* opens and closes: a late save leaves a later page alone */
let pageTab = "tasks";   /* the open tab: a live refresh leaves it as it is */
let pageFlight = false, pageDirty = false;  /* one read at a time; a change mid-read reads again */
let instructionSaves = 0;  /* a read from before a save must not bring the old text back */

/* opens a squad, blank and locked until it is read. The panel stays as it was, open or
   not, as from chat to chat */
function openPage(name){
  const squad = state.squads.find((g) => g.name === name);
  if (!squad || !mayLeaveSettings()) return;
  if (squad.members_talk || squad.leader !== state.current) leaveChat();
  closeDrawer(); closeSettings();
  if (state.page !== name){
    state.page = name; state.pageKey = squad.key;
    pageOpens++; pageView = null; pageSig = {}; pagePosts = POST_STEP; postSeen = null;
    clearPage(); taskDialog.close(); showTab(pageTab);
    refreshPage();
  }
  showMiddle(squad); loadPanel();
  if (!input.disabled) input.focus();
}

/* the squad's group chat, or its leader's own chat where it has none */
function showMiddle(squad){
  state.group = squad.members_talk;
  el("pane").classList.toggle("on-group", state.group); groupBox.hidden = !state.group;
  useBox(state.group ? squad.key : "");
  if (!state.group) return showChat(squad.leader);
  renderHeader(); renderBuffers(); groupToBottom(); seePosts();
}
/* whether the middle is no longer the open squad's: talk was switched, or it has a new
   leader and no group chat */
const middleMoved = (squad) => state.group !== squad.members_talk
  || (!state.group && state.current !== squad.leader);

/* empties every section and locks the controls, so nothing of the last squad can show
   on, or be saved to, the next one */
function clearPage(){
  for (const id of ["sp-members", "sp-columns", "sp-posts", "sp-direct", "sp-cards",
    "sp-paused", "sp-failed", "sp-groups"])
    el(id).replaceChildren();
  el("sp-stop").textContent = "Stop"; el("sp-stop").removeAttribute("aria-label");
  for (const box of [el("sp-waiting"), el("sp-finished"), el("sp-older"), el("sp-none"),
    el("sp-direct-older"), el("sp-direct-empty"), el("sp-instructions-problem"),
    el("sp-instructions-outside"), el("sp-groups-problem"), el("sp-outside-spend"),
    spForm.proxy])
    box.hidden = true;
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
  /* a draft keeps the text it was started from, which its save must name; the default is
     as the server sent it, but the value never holds a \r */
  const box = el("sp-instructions");
  if (box.value === box.defaultValue.replace(/\r\n?/g, "\n"))
    box.value = box.defaultValue = instructions;
  el("sp-repo").defaultValue = repo;
  el("sp-landing").defaultValue = landing;
  el("sp-limit").defaultValue = limit;
}

/* one box per usable permission group, ticked as the squad gives it. A group the squad
   gives that no longer exists is marked, and it refuses a new member until unticked */
function paintGroups(groups){
  checks(el("sp-groups"), "group",
    groups.map((g) => [g.name, g.missing ? `${g.name} (no longer exists)` : g.name]),
    groups.filter((g) => g.chosen).map((g) => g.name));
  const boxes = [...el("sp-groups").querySelectorAll("input")];
  for (const box of boxes) box.defaultChecked = box.checked;
  el("sp-groups-problem").hidden = !groups.some((g) => g.chosen && g.missing);
}

/* back to the chat in view: the squad and its dialog go (switchTo redraws the chrome) */
function closePage(){
  if (!state.page) return;
  state.page = null; state.group = false; pageOpens++; pageView = null; taskDialog.close();
  el("sp-stop").hidden = el("sp-waiting").hidden = true;
  el("pane").classList.remove("on-group"); groupBox.hidden = true;
  useBox("");
}

/* the top bar while a squad is open: its name, and who leads it */
function pageHeader(){
  const squad = state.squads.find((g) => g.name === state.page);
  el("title").textContent = "Squad " + state.page; el("title").title = "";
  document.title = "Squad " + state.page + " \u2013 Chief";
  el("model").textContent = squad
    ? ["Led by " + threadTitle(squad.leader), pageView && spendLine(pageView)]
      .filter(Boolean).join(" \u00b7 ") : "";
  el("model").classList.remove("spare");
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
  paintOutside(view);
  if (sectionChanged("finished", view.finished)) paintFinished(view.finished);
  if (sectionChanged("tasks", view.tasks)) paintTasks(view.tasks);
  if (sectionChanged("direct", [view.direct, view.direct_older])) paintDirect(view);
  const names = view.members.map((m) => m.name);
  if (sectionChanged("posts", [view.posts, numbers, view.older, names]))
    paintPosts(view, numbers);
  if (groupPinned && state.group) groupToBottom();
  showWakes();
  setSettings(view.repo || "", view.landing || "",
    view.limit == null ? "" : String(view.limit), view.members_talk, view.instructions);
  const problem = el("sp-instructions-problem");  /* why the file is not read, if it is not */
  problem.textContent = view.instructions_problem || "";
  problem.hidden = !view.instructions_problem;
  el("sp-instructions-outside").hidden = !view.outside;
  if (sectionChanged("proxy", [view.leader, view.proxy])) fillPageProxy(view.leader);
  if (sectionChanged("groups", view.permission_groups))
    paintGroups(view.permission_groups);
  lockPage(false); renderBuffers();  /* the statuses, here and in the sidebar */
  seePosts();
}

/* the members, each with the status its sidebar row has: one copy, so they agree. What
   waits on the owner goes by the statuses too */
function paintMembers(){
  if (!pageView) return;
  paintWaiting(pageView);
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

/* a chat named in the panel. On a phone the panel would cover it, so it closes */
function openFromPanel(tk){
  if (phone.matches) closePanel();
  switchTo(tk);
}

function memberRow(m){
  const li = make("li"), open = make("button", "link", m.name);
  open.type = "button"; open.dataset.key = m.thread;
  open.title = chatNames.has(m.thread) ? m.thread : "";  /* the id, behind its label */
  open.onclick = () => openFromPanel(m.thread);
  li.append(open, span("sp-role", m.role === "leader" ? "Leader" : "Member"),
    span("sp-state", m.words));
  return li;
}

/* what waits on the owner, above the chat: why the squad is stopped, whose mail the
   leader's hourly wake limit holds, the sessions an error ended, the pairs the loop guard
   paused, and the cards. In the leader's own chat its own cards and error show already */
function paintWaiting(view){
  const elsewhere = (thread) => state.group || thread !== state.current;
  const cards = view.cards.filter((c) => elsewhere(c.thread));
  const failed = view.members.filter((m) =>
    statusOf[m.thread]?.status === "error" && elsewhere(m.thread))
    .map((m) => [m.thread, statusOf[m.thread].reason]);
  const names = view.mail_waiting, paused = view.paused;
  const box = el("sp-waiting"), was = box.offsetHeight;
  if (!sectionChanged("waiting", [view.stopped, view.spent, view.limit, names, paused,
    cards, failed])) return;
  box.hidden = !(view.stopped || names.length || paused.length || cards.length
    || failed.length);
  paintStopped(view);
  el("sp-mail-waiting").hidden = !names.length;
  el("sp-mail-waiting").textContent = `Mail waiting from ${names.join(", ")}, `
    + "read once the hourly wake limit lifts";
  paintPaused(paused); paintFailed(failed); paintCards(cards);
  /* it takes its room from the chat below, which stays at its end */
  if (box.offsetHeight === was) return;
  if (state.group ? groupPinned : pinned) (state.group ? groupToBottom : toBottom)();
}

/* a squad at its limit can't be resumed until that is raised */
function paintStopped({stopped, spent, limit}){
  const full = limit != null && spent >= limit;
  el("sp-stopped").hidden = !stopped; el("sp-raise").hidden = !full;
  el("sp-stopped").firstElementChild.textContent = full
    ? `Stopped at its ${money(limit)} limit. Raise the limit, then resume it.`
    : "Stopped. Its members wait until you resume it.";
}
el("sp-raise").onclick = () => {
  showTab("settings");
  if (panel.hidden) openPanel(el("sp-limit")); else el("sp-limit").focus();
};

/* the sessions whose last turn an error ended, such as a limit of the model's */
function paintFailed(failed){
  el("sp-failed").hidden = !failed.length;
  setItems(el("sp-failed"), failed.map(([thread, reason]) => {
    const li = make("li"), open = make("button", "link", "Open " + threadTitle(thread));
    open.type = "button"; open.dataset.key = thread; open.onclick = () => switchTo(thread);
    li.append(span(null, `${threadTitle(thread)} stopped on an error: ${reason}`), open);
    return li;
  }));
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

/* shows one tab's panel and marks its tab, which a live refresh leaves as it is */
function showTab(name){ pageTab = name; openTab(el("sp-tab-" + name)); }
wireTabs(el("sp-tabs"), (tab) => showTab(tab.dataset.tab));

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
    open.onclick = () => openFromPanel(tk);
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
/* reads POST_STEP more of the newest rows, for the posts and the direct log alike */
function showOlder(){ pagePosts += POST_STEP; refreshPage(); }
el("sp-older").onclick = showOlder;
el("sp-direct-older").onclick = showOlder;
/* a switch saves as it is flipped, and a refusal flips it back */
spForm.talk.onchange = async () => {
  const box = el("sp-talk"), talk = box.checked, open = pageOpens;
  const saved = await savePage(spForm.talk, "/squads/members-talk",
    {squad: state.page, talk});
  if (!saved && open === pageOpens) box.checked = !talk;
};
/* the ticked groups are saved as a whole; each box then keeps what was saved, since the
   save's reset would otherwise untick it */
spForm.groups.onsubmit = (e) => {
  e.preventDefault();
  const boxes = [...el("sp-groups").querySelectorAll("input")];
  const groups = boxes.filter((box) => box.checked).map((box) => box.value);
  savePage(spForm.groups, "/squads/permission-groups", {squad: state.page, groups},
    () => { for (const box of boxes) box.defaultChecked = groups.includes(box.value); });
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
