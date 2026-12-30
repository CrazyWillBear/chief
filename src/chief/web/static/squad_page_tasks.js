
/* The squad page's tasks: the columns of cards, and the dialog that reads, makes
   and edits one task. */

const COLUMNS = [["waiting", "Waiting"], ["todo", "To do"], ["in_progress", "In progress"],
  ["done", "Done"], ["cancelled", "Cancelled"]];
const STATUS_LABEL = Object.fromEntries(COLUMNS);
const taskDialog = el("task-dialog"), taskForm = el("task-form");
let taskNumber = null;   /* the task on the dialog; null for a new one */
let taskSnap = null;     /* the task as its form opened: a save sends only what changed */
let taskOpen = 0;  /* counts the dialog's opens: a late save closes only its own */

/* a column for each status that holds a task; none for an empty board. Done folds
   shut, and stays as the owner left it across refreshes. */
function paintTasks(tasks){
  const shown = COLUMNS.filter(([status]) => tasks.some((t) => t.status === status));
  const doneOpen = !!el("sp-columns").querySelector(":scope > details")?.open;
  setItems(el("sp-columns"), shown.map(([status, label]) => {
    const held = tasks.filter((t) => t.status === status);
    const list = make("ul", "sp-list");
    list.append(...held.map(taskCard));
    if (status !== "done"){
      const col = make("section", "col");
      col.dataset.status = status;
      col.append(make("h4", null, label), list); return col;
    }
    const col = make("details", "col"), summary = make("summary");
    col.open = doneOpen; col.dataset.status = status;
    summary.dataset.key = "done-column";  /* setItems keeps focus on it */
    summary.append(make("h4", null, `${label} (${held.length})`));
    col.append(summary, list); return col;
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

const numbersOf = () => pageView.tasks.map((t) => t.number);
const taskNamed = (number) => pageView?.tasks.find((t) => t.number === number);

/* the task on the dialog, read: its text, who has it, what it waits on, its result
   and its notes, newest last */
function openTaskRead(number){
  const t = taskNamed(number); if (!t) return;
  taskOpen++; taskNumber = number; taskSnap = null;
  el("task-title").textContent = `#${t.number} ${t.name}`;
  setMarkdown(el("task-desc"), t.description); linkTasks(el("task-desc"), numbersOf());
  el("task-status").textContent = STATUS_LABEL[t.status] || t.status;
  el("task-for").textContent = t.assignees.join(", ") || "Nobody yet";
  el("task-waits").textContent = t.waits_on.map((n) => "#" + n).join(", ") || "Nothing";
  setMarkdown(el("task-result"), t.result);
  el("task-notes").replaceChildren(...t.notes.map((n) => postItem(n, numbersOf())));
  el("task-read").hidden = false; el("task-edit").hidden = true;
  el("task-edit-btn").hidden = false; el("task-save").hidden = true;
  taskDialog.showModal();
}

/* the task on the dialog, as a form: a new task (number null) or an edit. The checkboxes
   offer the members and the task's own names, so a save keeps what the task had */
function openTaskForm(number){
  if (!pageView) return;  /* the squad's first read hasn't landed: nothing to offer yet */
  const t = number == null
    ? {name: "", description: "", status: "todo", assignees: [], depends_on: []}
    : taskNamed(number);
  if (!t) return;
  taskOpen++; taskNumber = number;
  taskSnap = number == null ? null : {name: t.name, description: t.description,
    status: t.status, note: "", depends_on: t.depends_on, assignees: t.assignees};
  taskField("name").value = t.name; taskField("description").value = t.description;
  taskField("note").value = ""; taskField("status").value = t.status;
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
  const name = state.page, number = taskNumber, open = taskOpen;
  const form = {name: taskField("name").value.trim(), description: taskField("description").value,
    status: taskField("status").value, note: taskField("note").value.trim(),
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
  if (open === taskOpen) taskDialog.close();
  refreshPage();
}

el("sp-newtask").onclick = () => openTaskForm(null);
el("task-close").onclick = () => taskDialog.close();
el("task-edit-btn").onclick = () => openTaskForm(taskNumber);
taskForm.onsubmit = saveTask;
