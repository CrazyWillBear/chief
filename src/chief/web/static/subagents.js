/* The open chat's subagents: a line above the message box, and the list it opens
   upward. Each `subagents` frame holds them all, in the order they started. A row is
   built once and filled again by each, so the focus and what is open stay. A subagent's
   name, task and words are its own: they are only ever set as text. */
const bar = el("bar"), sheet = el("sheet");
let runs = [];
const runRows = new Map();  /* id -> {li, mark, fill, tick} */
const LONG_TASK = 220;  /* characters from which a task is cut short until asked for */
const WHY = {
  needs_ok: "It asked for your OK.",
  asked: "It asked chief a question and is waiting for the answer. You don\u2019t need to do anything.",
  queued: "Only so many subagents can work at once. It starts when one is free.",
  working: "",
  finished: "Its result is in the chat.",
  failed: "Something went wrong, so it stopped. What it had is in the chat.",
  timed_out: "It asked a question, got no answer in time and stopped. What it had is in the chat.",
  cancelled: "It was cancelled.",
  budget: "The spending budget ran out, so it stopped.",
  squad: "Its squad was stopped, so it stopped."};

function resetRuns(){ showRuns(false); onRuns([]); }
function onRuns(list){ runs = list; drawRuns(); }
function showRuns(open){
  sheet.hidden = !open; bar.setAttribute("aria-expanded", String(open));
  if (open) runRows.forEach((row) => row.tick());
}
const cardOf = (id) => log.querySelector(`.approval[data-subagent="${CSS.escape(id)}"]`);

/* the chat list's own round mark, with the initial of the subagent's name */
function paintMark(icon, {status, name}){
  const [face, , badge] = icon.children, mark = RUN_STATES[status]?.[1] ?? "idle";
  if (mark === "done") face.innerHTML = CHECK_ICON;
  else face.textContent = initialOf(name);
  if (icon.dataset.status !== mark) badge.innerHTML = BADGES[mark] || "";
  icon.dataset.status = mark;
}

/* a row's permission groups, marked as a chat's are in the header. `view` is the chat's
   settings, which hold the colors: without it, the first is only named */
function listMarks(view, names){
  const marks = view ? rankMarks(view.page, names, view.settings.other_people)
    : {top: null, dots: [], more: 0};
  const top = marks.top ?? (names.length ? {name: names[0]} : null);
  return top ? rankNodes(top, marks) : [];
}
const listTags = (view, names) => names.map((name) => {
  const tag = span("hp-tag");
  tag.append(dotOf(view?.page.groups.find((g) => g.name === name) ?? {}), name); return tag;
});

function runRow(){
  let run, allShown = false;
  const li = make("li", "hp-row"), sum = make("button", "hp-sum"), icon = makeIcon();
  const who = span("hp-who"), top = span("hp-top"), name = span("hp-name");
  const marks = span("hp-lists"), said = span("sr"), task = span("hp-task");
  const end = span("hp-state"), word = span("hp-word"), meta = span("hp-meta");
  sum.type = "button"; sum.setAttribute("aria-expanded", "false");
  marks.setAttribute("aria-hidden", "true");
  top.append(name, said, marks); who.append(top, task); end.append(word, meta);
  sum.append(icon, who, end);

  const more = make("div", "hp-more"), why = make("p", "hp-why"), list = make("dl");
  const pair = (title) => {
    const dt = make("dt", null, title), dd = make("dd"); list.append(dt, dd); return [dt, dd];
  };
  const action = (cls, words, act) => {
    const b = make("button", cls, words); b.type = "button"; b.onclick = act; return b;
  };
  const show = action("link hp-show", "Show the question in the chat", () => {
    const card = cardOf(run.id);
    showRuns(false); if (phone.matches) closePanel();
    card.scrollIntoView({block: "nearest"}); card.focus({preventScroll: true});
  });
  const full = span("hp-full");
  const whole = action("link hp-whole", "Show the whole task", () => {
    allShown = true; fill(run, ownView()); sum.focus();
  });
  pair("Task")[1].append(full, whole);
  const [noteName, note] = pair("Latest"), [, tags] = pair("Permission groups");
  const [, model] = pair("Its model"), [, effort] = pair("Its effort");
  const [, used] = pair("It has used"), [forName, ran] = pair("Running");
  const acts = make("div", "hp-acts");
  const cancel = action("box", "Cancel subagent", async () => {
    const thread = state.current, {id, name: called} = run;
    if (!await ask(`Cancel the ${called}?`, "It stops now. Chief is told, with its last "
      + "note. This can\u2019t be undone.", "Cancel subagent", null, "Keep it")) return;
    const reason = await postJSON("/subagents/cancel", {thread, id});
    if (reason) notice(`Not cancelled: ${reason}.`, "bad");
  });
  acts.append(cancel); more.append(why, show, list, acts); more.hidden = true;
  li.append(sum, more);
  sum.onclick = () => {
    more.hidden = !more.hidden;
    sum.setAttribute("aria-expanded", String(!more.hidden));
    if (!more.hidden) li.scrollIntoView({block: "nearest"});
  };

  const mark = makeIcon();
  const tick = () => {
    const now = Date.now() / 1000;
    meta.textContent = runMeta(run, now);
    ran.textContent = run.status === "queued" && !run.tokens ? "Not started"
      : spanOfTime((run.ended ?? now) - run.started);
  };
  function fill(r, view){
    run = r;
    const over = !!r.outcome, long = r.task.length > LONG_TASK && !allShown;
    paintMark(icon, r); paintMark(mark, r);
    name.textContent = r.name; task.textContent = r.task;
    said.textContent = r.groups.length ? `, permission groups: ${r.groups.join(", ")}` : "";
    marks.replaceChildren(...listMarks(view, r.groups));
    word.textContent = RUN_STATES[r.status]?.[0] ?? r.status; word.dataset.state = r.status;
    why.textContent = WHY[r.status] ?? ""; why.hidden = !why.textContent;
    show.hidden = !(r.status === "needs_ok" && cardOf(r.id));
    full.textContent = r.task; full.classList.toggle("hp-clamp", long); whole.hidden = !long;
    noteName.textContent = over ? "Last note" : "Latest";
    note.textContent = r.last_message || "Nothing yet";
    tags.replaceChildren(...r.groups.length ? listTags(view, r.groups)
      : [r.same_as_chat ? "Same as the chat" : "None named"]);
    model.textContent = r.model ?? "Not chosen yet";
    effort.textContent = r.effort ?? "None";
    used.textContent = !r.tokens ? "Nothing yet" : `${shortTokens(r.tokens)} tokens of its own, `
      + (!r.cost ? "cost not known" : r.cost < 0.01 ? "under $0.01" : `about ${money(r.cost)}`);
    forName.textContent = over ? "Ran for" : "Running";
    if (over && document.activeElement === cancel) sum.focus({preventScroll: true});
    acts.hidden = over;
    tick();
  }
  return {li, mark, fill, tick};
}

function drawRuns(){
  /* the line keeps its room with none, so nothing moves as they come and go */
  el("shelf").hidden = boxFinished() && !runs.length;
  bar.hidden = !runs.length;
  if (!runs.length) showRuns(false);
  for (const id of runRows.keys())
    if (!runs.some((r) => r.id === id)) runRows.delete(id);
  const view = ownView();
  const rows = runs.map((r) => {
    if (!runRows.has(r.id)) runRows.set(r.id, runRow());
    const row = runRows.get(r.id); row.fill(r, view); return row;
  });
  placeRows(el("bar-marks"), rows.map((row) => row.mark));
  placeRows(el("runs"), rows.map((row) => row.li));
  const {head, attention} = runsSummary(runs);
  el("bar-head").textContent = attention ? head + ", " : head;
  el("bar-attention").textContent = attention;
  el("runs-foot").textContent = runs.some((r) => r.outcome)
    ? "Stopped subagents leave this list when you send your next message."
    : "A subagent that stops stays here until your next message.";
}

bar.onclick = () => showRuns(sheet.hidden);
el("shut").onclick = () => { showRuns(false); bar.focus(); };
/* only the times move by themselves */
setInterval(() => { if (!sheet.hidden) runRows.forEach((row) => row.tick()); }, 1000);
/* Escape steps back one thing: an open row, then the list. Caught on the way down, so
   the panel behind it stays; a dialog, a menu, the drawer or a list of completions over
   it takes its own */
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || !sheet.getClientRects().length || panel.contains(e.target)
    || !el("complete").hidden || document.body.classList.contains("drawer")
    || document.querySelector("dialog[open], :popover-open:not(#tip)")) return;
  const open = e.target.closest?.(".hp-row")?.querySelector(".hp-sum[aria-expanded=true]");
  if (open){ open.click(); open.focus(); }
  else {
    const inside = sheet.contains(e.target);
    showRuns(false);
    if (inside) bar.focus();  /* from anywhere else, the focus stays where it is */
  }
  e.preventDefault();
}, true);
