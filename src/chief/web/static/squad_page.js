
/* The squad page: one squad's members, finished sessions, tasks, board and settings,
   shown in place of the chat. Every squad frame and each member's activity re-reads
   it, and a section repaints only when its data changed, so a draft or the focus
   survives a refresh. Every change goes through the squad routes, which refuse what
   the /squad command refuses. */

const POST_STEP = 50;  /* posts per read; "Show older posts" adds this many */
const COLUMNS = [["waiting", "Waiting"], ["todo", "To do"], ["in_progress", "In progress"],
  ["done", "Done"], ["cancelled", "Cancelled"]];
const STATUS_LABEL = Object.fromEntries(COLUMNS);
const spForm = {post: el("sp-post-form"), repo: el("sp-repo-form"),
  limit: el("sp-limit-form"), proxy: el("sp-proxy-form")};
const taskDialog = el("task-dialog"), taskForm = el("task-form");
let pageView = null;     /* the open squad as the server last read it */
let pageSig = {};        /* section -> the JSON it last painted */
let pagePosts = POST_STEP;
let pageFlight = false, pageDirty = false;  /* one read at a time; a change mid-read reads again */
let taskNumber = null;   /* the task on the dialog; null for a new one */
let taskSnap = null;     /* the task as its form opened: a save sends only what changed */

/* shows one squad in place of the chat, blank and locked until that squad is read */
function openPage(name){
  if (state.page === name) return;
  closeDrawer();
  state.page = name; pageView = null; pageSig = {}; pagePosts = POST_STEP;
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
  for (const box of [el("sp-finished"), el("sp-older"), spForm.proxy]) box.hidden = true;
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
  state.page = null; pageView = null; taskDialog.close();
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
      const name = state.page;
      const view = await getJSON(
        `/squads/page?squad=${encodeURIComponent(name)}&posts=${pagePosts}`);
      if (state.page !== name) continue;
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
  if (sectionChanged("head", [view.stopped, view.spent, view.limit, view.uncosted])) paintHead(view);
  if (sectionChanged("members", view.members))
    setItems(el("sp-members"), view.members.map(memberRow));
  if (sectionChanged("finished", view.finished)) paintFinished(view.finished);
  if (sectionChanged("tasks", view.tasks)) paintTasks(view.tasks);
  if (sectionChanged("posts", [view.posts, numbers, view.older])) paintPosts(view, numbers);
  setSettings(view.repo || "", view.landing || "",
    view.limit == null ? "" : String(view.limit));
  if (sectionChanged("proxy", [view.leader, view.proxy])) fillPageProxy(view.leader);
  lockPage(false);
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
    span("sp-state", m.state));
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

/* the four columns once a task exists; none for an empty board */
function paintTasks(tasks){
  const box = el("sp-columns");
  if (!tasks.length){ box.replaceChildren(make("p", "quiet", "No tasks yet.")); return; }
  const shown = COLUMNS.filter(([status]) =>
    status !== "cancelled" || tasks.some((t) => t.status === "cancelled"));
  setItems(box, shown.map(([status, label]) => {
    const col = make("section", "col"), list = make("ul", "sp-list");
    col.dataset.status = status;
    list.append(...tasks.filter((t) => t.status === status).map(taskCard));
    col.append(make("h4", null, label), list); return col;
  }));
}

function taskCard(t){
  const li = make("li", "task"), open = make("button", "link", `#${t.number} ${t.name}`);
  open.type = "button"; open.dataset.key = "task-" + t.number;
  open.onclick = () => openTaskRead(t.number);
  li.append(open);
  if (t.assignees.length) li.append(make("p", "meta", "For " + t.assignees.join(", ")));
  if (t.waits_on.length)
    li.append(make("p", "meta", "Waits on " + t.waits_on.map((n) => "#" + n).join(", ")));
  if (t.result){
    const result = make("div", "md"); setMarkdown(result, t.result);
    linkTasks(result, numbersOf()); li.append(result);
  }
  return li;
}

function paintPosts(view, numbers){
  setItems(el("sp-posts"), view.posts.map((p) => {
    const li = make("li", "post"), body = make("div", "md");
    const age = agoAt(p.at, Date.now());
    li.append(make("p", "meta", `${p.author}, ${age === "now" ? "just now" : age + " ago"}`), body);
    setMarkdown(body, p.text); linkTasks(body, numbers);  /* markdown renders no raw HTML */
    return li;
  }));
  el("sp-older").hidden = !view.older;
}

/* a "#N" that names a task, as a button that opens it */
function taskLink(number){
  const b = make("button", "link task-ref", "#" + number); b.type = "button";
  b.onclick = () => openTaskRead(number); return b;
}

/* turns each "#N" naming a task into a link, in the text of a rendered node, but never
   inside a link, code or a block of code */
function linkTasks(node, numbers){
  const walk = document.createTreeWalker(node, NodeFilter.SHOW_TEXT), texts = [];
  for (let t = walk.nextNode(); t; t = walk.nextNode()) texts.push(t);
  for (const t of texts){
    if (t.parentElement.closest("a, code, pre")) continue;
    const pieces = taskRefs(t.data, numbers);
    if (pieces.some((p) => typeof p !== "string"))
      t.replaceWith(...pieces.map((p) => typeof p === "string" ? p : taskLink(p.number)));
  }
}

const numbersOf = () => pageView.tasks.map((t) => t.number);
const taskNamed = (number) => pageView?.tasks.find((t) => t.number === number);

/* the task on the dialog, read: its text, who has it, what it waits on, its result */
function openTaskRead(number){
  const t = taskNamed(number); if (!t) return;
  taskNumber = number; taskSnap = null;
  el("task-title").textContent = `#${t.number} ${t.name}`;
  setMarkdown(el("task-desc"), t.description); linkTasks(el("task-desc"), numbersOf());
  el("task-status").textContent = STATUS_LABEL[t.status] || t.status;
  el("task-for").textContent = t.assignees.join(", ") || "Nobody yet";
  el("task-waits").textContent = t.waits_on.map((n) => "#" + n).join(", ") || "Nothing";
  setMarkdown(el("task-result"), t.result);
  el("task-read").hidden = false; el("task-edit").hidden = true;
  el("task-edit-btn").hidden = false; el("task-save").hidden = true;
  taskDialog.showModal();
}

/* the task on the dialog, as a form: a new task (number null) or an edit. The checkboxes
   offer the members and the task's own names, so a save keeps what the task had */
function openTaskForm(number){
  if (!pageView) return;  /* the squad's first read hasn't landed: nothing to offer yet */
  const t = number == null
    ? {name: "", description: "", status: "todo", result: "", assignees: [], depends_on: []}
    : taskNamed(number);
  if (!t) return;
  taskNumber = number;
  taskSnap = number == null ? null : {name: t.name, description: t.description,
    status: t.status, result: t.result, depends_on: t.depends_on, assignees: t.assignees};
  taskField("name").value = t.name; taskField("description").value = t.description;
  taskField("result").value = t.result; taskField("status").value = t.status;
  const members = pageView.members.filter((m) => m.role === "member").map((m) => m.name);
  const names = [...new Set([...members, ...t.assignees])];
  checks(el("task-assignees"), "assignee", names.map((n) => [n, n]), t.assignees);
  const others = numbersOf().filter((n) => n !== number);
  const deps = [...new Set([...others, ...t.depends_on])];
  checks(el("task-deps"), "dep", deps.map((n) => [n, `#${n} ${taskNamed(n)?.name ?? ""}`.trim()]),
    t.depends_on);
  el("task-title").textContent = number == null ? "New task" : `#${number} ${t.name}`;
  el("task-read").hidden = true; el("task-edit").hidden = false;
  el("task-edit-btn").hidden = true; el("task-save").hidden = false;
  taskDialog.showModal(); taskField("name").focus();
}

const taskField = (name) => taskForm.querySelector(`[name="${name}"]`);
const checkedValues = (name) =>
  [...taskForm.querySelectorAll(`[name="${name}"]:checked`)].map((c) => c.value);

/* checkboxes for a list: each option is [value, label], checked when its value is in `on` */
function checks(box, name, options, on){
  box.replaceChildren(...options.map(([value, label]) => {
    const l = make("label", "check"), c = make("input");
    c.type = "checkbox"; c.name = name; c.value = String(value); c.checked = on.includes(value);
    l.append(c, " " + label); return l;
  }));
}

/* saves the task form: only the fields that changed go, and a refusal keeps the form */
async function saveTask(e){
  e.preventDefault();
  const name = state.page, number = taskNumber;
  const form = {name: taskField("name").value.trim(), description: taskField("description").value,
    status: taskField("status").value, result: taskField("result").value,
    depends_on: checkedValues("dep").map(Number), assignees: checkedValues("assignee")};
  /* a new task left at To do is not sent as one: with unfinished dependencies the
     server holds it as waiting, which this form has no option for */
  if (taskSnap == null && form.status === "todo") delete form.status;
  const change = taskSnap ? taskChange(taskSnap, form) : form;
  if (!Object.keys(change).length){ taskDialog.close(); return; }
  const body = {squad: name, ...change};
  if (number != null) body.number = number;
  const reason = await postJSON("/squads/tasks", body);
  if (reason){ notice(reason, "bad"); return; }
  taskDialog.close(); refreshPage();
}

/* a page form's save: a refusal's text is shown and what was typed is kept; a save
   empties the form and reads the squad again. True when it saved and that squad's page
   is still open */
async function savePage(form, path, body){
  const name = state.page;
  const reason = await postJSON(path, body);
  if (reason){ notice(reason, "bad"); return false; }
  if (state.page !== name) return false;
  form.reset(); refreshPage();
  return true;
}

/* fills the leader's proxy select. A read that fails is forgotten, so the page's next
   read makes it again; a read overtaken by a newer one (or a closed page) changes nothing */
async function fillPageProxy(leader){
  const name = state.page, sig = pageSig.proxy;
  const wanted = () => state.page === name && pageSig.proxy === sig;
  if (!await fillProxy(leader, el("sp-proxy"), spForm.proxy, wanted) && wanted())
    delete pageSig.proxy;
}

el("sp-stop").onclick = () => {
  const v = pageView;
  if (v) sendSquad(v.stopped ? "/squads/resume" : "/squads/stop", {squad: v.name});
};
el("sp-newtask").onclick = () => openTaskForm(null);
el("sp-older").onclick = () => { pagePosts += POST_STEP; refreshPage(); };
el("task-close").onclick = () => taskDialog.close();
el("task-edit-btn").onclick = () => openTaskForm(taskNumber);
taskForm.onsubmit = saveTask;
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
