/* the sidebar's squad moves: drag and drop, the row menu, and the dialog that asks
   for a new session, a deleted squad, or a leader's successor */
const DRAG_TYPE = "application/x-chief-thread";
const navEl = el("buffers"), dragout = el("dragout");
const sqDialog = el("squad-ask"), sqForm = el("sq-form");
/* the thread being dragged: dataTransfer can't be read in dragover */
let dragged = null;

/* a squad request: a refusal's text is shown, as is what a success has to say; the
   chats the server deleted, of those it may have (`gone`), leave the page. The sidebar
   then reloads, so it shows what stayed. Resolves to the refusal, or null */
async function sendSquad(path, body, gone = []){
  const reason = await postJSON(path, body, notice);
  if (reason) notice(reason, "bad");
  gone = await unlisted(gone);  /* a guarded or busy one stayed */
  gone.forEach((tk) => forgetChat(tk));
  await loadSessions(); return reason;
}

/* those of the threads the server no longer lists; none when it can't be asked */
async function unlisted(threads){
  const listed = threads.length ? await getJSON("/sessions") : null;
  return listed ? threads.filter((tk) => !listed.some((s) => s.thread === tk)) : [];
}

/* the move a drag or a menu item asks for; a leader leaving asks first */
async function doMove(from, to){
  const move = squadMove(state.squads, from, to);
  if (!move) return;
  closeDrawer();  /* on a narrow screen the drawer would cover the notice */
  if (move.leaderLeaves) return leaderOut(move.leaderLeaves, false);
  await sendSquad(`/squads/${move.path}`, move.body);
}

/* where a drag is over: a row, a squad's header or the take-out zone; else null */
function dropTarget(target){
  if (target.closest("#dragout")) return {out: true};
  const li = target.closest("#buflist li");
  if (!li) return null;
  if (li.dataset.squad) return {squad: li.dataset.squad};
  return sessionOf(li.dataset.thread)?.draft ? null : {thread: li.dataset.thread};
}

/* lights the one drop target a drag is over, and no other */
function lightDrop(target){
  for (const x of navEl.querySelectorAll(".over")) x.classList.remove("over");
  target?.classList.add("over");
}

navEl.addEventListener("dragstart", (e) => {
  const li = e.target.closest("#buflist li");
  if (!li?.dataset.thread) return;
  dragged = li.dataset.thread;
  e.dataTransfer.setData(DRAG_TYPE, dragged);
  e.dataTransfer.effectAllowed = "move";
  /* shown a tick late: hiding it during dragstart can blank the drag image */
  setTimeout(() => { dragout.hidden = !squadOf(state.squads, dragged); });
});
navEl.addEventListener("dragover", (e) => {
  const to = dropTarget(e.target);
  const drop = to && e.dataTransfer.types.includes(DRAG_TYPE)
    && squadMove(state.squads, dragged, to);
  lightDrop(drop ? e.target.closest("#dragout, #buflist li") : null);
  if (drop) e.preventDefault();
});
navEl.addEventListener("drop", (e) => {
  e.preventDefault();  /* or Firefox opens the dragged text as a link */
  const to = dropTarget(e.target), from = dragged;
  lightDrop(null);
  if (to && from) doMove(from, to);
});
navEl.addEventListener("dragend", () => {
  dragged = null; dragout.hidden = true; lightDrop(null);
});

/* Main is never deleted, so its guard only says who may clear it */
function guardLabel(tk, shielded){
  if (tk === "web:main")
    return shielded ? "Unguard: agents can clear it too, with your OK"
      : "Guard: only you can clear it";
  return shielded ? "Unguard: you and agents can delete or clear it again"
    : "Guard: it can't be deleted, and only you can clear it";
}

/* the row menu: the chat's own actions, then every move a drag makes, so a touch screen
   can too. The moves are one per chat, so they would push the rest out of sight */
function openRowMenu(tk, anchor){
  const home = squadOf(state.squads, tk), moves = [];
  const done = finishedOf(tk), s = sessionOf(tk) || done;
  const member = !!home && home.leader !== tk;
  /* a finished chat is only read: it moves nowhere */
  if (!done) {
    if (home) moves.push([`Take out of ${home.name}`, {out: true}]);
    else {
      for (const g of state.squads) moves.push([`Add to ${g.name}`, {squad: g.name}]);
      for (const x of state.sessions)
        if (x.thread !== tk && !x.draft && !squadOf(state.squads, x.thread))
          moves.push([`Join a new squad led by ${threadTitle(x.thread)}`,
            {thread: x.thread}]);
    }
  }
  const items = [];
  /* a member's pin waits for its squad's leader; no time yet, nothing to pin */
  if (!done && s.last && !member)
    items.push([s.pinned ? "Unpin" : "Pin", () => togglePin(tk)]);
  /* else nothing is stored for the server to guard; a verified chat stays guarded,
     so only its unverify is offered, and only a chat on the owner's surfaces verifies */
  if (s?.last || done) {
    if (s.verified)
      items.push(["Unverify: its messages are no longer the lead's",
        () => toggleVerify(tk, true)]);
    else {
      items.push([guardLabel(tk, s.shielded),
        () => toggleShield(tk, s.shielded)]);
      if (s.verifiable)
        items.push(["Verify: its messages to others count as yours",
          () => toggleVerify(tk, false)]);
    }
  }
  /* the first item takes the focus, so Delete is never it */
  const own = items.length;
  items.push(...moves.map(([label, to]) => [label, () => doMove(tk, to)]));
  if (!done && deletable(s) && !s.draft)
    items.splice(own || items.length, 0, ["Delete chat", () => delBuf(tk)]);
  /* a touch screen can't hover the row's icon for its words */
  const touch = matchMedia("(hover: none)").matches;
  showMenu(anchor, items, touch && !done ? statusLine(statusOf[tk]) : "");
}

/* a squad header's buttons, for a touch screen, which has no hover to show them */
const openSquadMenu = (name, anchor) => showMenu(anchor, [
  [`New session in ${name}`, () => newInSquad(name)],
  [`Delete squad ${name}`, () => deleteSquad(name)]]);

/* shows the menu at a row's button: the words, if any, then an item for each
   [label, act] */
function showMenu(anchor, entries, words = ""){
  const menu = el("rowmenu"), items = entries.map(([label, act]) => {
    const b = make("button", "", label); b.type = "button";
    b.onclick = () => { menu.hidePopover(); act(); };
    return b;
  });
  menu.replaceChildren(...(items.length ? items
    : [make("p", "", "Nothing to move it to yet.")]));
  if (words) menu.prepend(make("p", "words", words));
  menu.showPopover();
  /* under the button with its right edge on the button's */
  const r = anchor.getBoundingClientRect();
  placePopover(menu, r.right - menu.offsetWidth, r.bottom + 4);
  items[0]?.focus();
}

/* puts an open popover at a point, pulled back inside the window when a long label or
   a low row would push it off the edge */
function placePopover(node, left, top){
  const fit = (at, size, room) => Math.max(8, Math.min(at, room - size - 8));
  Object.assign(node.style, {inset: "auto",  /* first: left and top below replace it */
    left: `${fit(left, node.offsetWidth, innerWidth)}px`,
    top: `${fit(top, node.offsetHeight, innerHeight)}px`});
}

const SQ_OK = {new: "Create", delete: "Delete", leader: "Continue"};
const showField = (id, on) => { el(id).hidden = !on; el(id).disabled = !on; };

/* shows the fields this dialog's mode and leader choice need; the rest are disabled */
function syncSquadForm(){
  const mode = sqDialog.dataset.mode, how = sqForm.elements.how.value;
  /* the schedules named only while the box that ends them is ticked */
  el("sq-ending").hidden = !(sqForm.elements.chats.checked && el("sq-ending").textContent);
  showField("sq-how", mode === "leader");
  showField("sq-new", mode === "new" || (mode === "leader" && how === "create"));
  showField("sq-chats", mode === "delete" || (mode === "leader" && how === "delete"));
  showField("sq-job", mode === "new");
  el("sq-message").required = sqForm.elements.temporary.checked;
  const name = el("sq-name");
  name.setCustomValidity(threadTaken("web:" + name.value.trim())
    ? "A chat has that name already" : "");
}
sqForm.oninput = sqForm.onchange = syncSquadForm;
el("sq-cancel").onclick = () => sqDialog.close();

/* the squad dialog: resolves to the owner's answers, or null when cancelled */
function askSquad(title, body, mode, members = [], ending = ""){
  el("sq-title").textContent = title; el("sq-body").textContent = body;
  el("sq-ending").textContent = ending;
  el("sq-ok").textContent = SQ_OK[mode];
  sqForm.reset(); sqDialog.dataset.mode = mode;
  el("sq-member").replaceChildren(
    ...members.map((tk) => new Option(threadTitle(tk), tk)));
  el("sq-models").replaceChildren(...state.models.map((m) => new Option(m)));
  /* with no one else in the squad, only a new leader or the delete is left to choose */
  sqForm.querySelector("input[value=promote]").disabled = !members.length;
  if (!members.length) sqForm.elements.how.value = "create";
  syncSquadForm();
  sqDialog.returnValue = ""; sqDialog.showModal();
  return new Promise((done) => {
    sqDialog.onclose = () =>
      done(sqDialog.returnValue === "ok" ? squadAnswers() : null);
  });
}
function squadAnswers(){
  const f = new FormData(sqForm);
  return {how: f.get("how"), member: f.get("member") || "",
    name: (f.get("name") || "").trim(), model: f.get("model") || "",
    effort: f.get("effort") || "", chats: f.get("chats") === "on",
    temporary: f.get("temporary") === "on", message: f.get("message") || ""};
}

/* a new session in a squad, named, with its model and effort */
async function newInSquad(name){
  const a = await askSquad(`New session in ${name}`,
    "The new chat joins the squad.", "new");
  if (a) await sendSquad("/squads/add",
    {squad: name, session: a.name, model: a.model, effort: a.effort,
      temporary: a.temporary, message: a.message});
}

/* the owner's answer on the commands of these chats, which a delete would take: null when
   cancelled, true when they stay, false when they end (or none is asked about). got is
   what endingSchedules() said of the chats */
async function askCommands(got, threads, title){
  const schedules = scheduleQuestion(got, threads);
  if (!schedules) return false;
  const answer = await ask(title,
    "Everything said in a deleted chat is erased. This can't be undone.", "Yes", schedules);
  return answer ? answer === "keep" : null;
}

/* the squad goes; its chats stay unless the owner ticks the box for the made ones, and
   then the owner also says what happens to their commands */
async function deleteSquad(name){
  const squad = state.squads.find((g) => g.name === name);
  if (!squad) return;  /* gone since it was asked about */
  const got = await endingSchedules(squad.made);
  if (!got) return;
  const title = `Delete squad ${name}?`;
  const a = await askSquad(title,
    "Its chats stay, unless you tick the box for the ones made for it. "
      + "The squad's Instructions.md is deleted with it.", "delete", [], got.wakes);
  if (!a) return;
  const keep = a.chats ? await askCommands(got, squad.made, title) : false;
  if (keep === null) return;
  const refusal = await deleteSquadNow(squad, a.chats, got.ids, keep);
  if (refusal === SCHEDULES_CHANGED) await deleteSquad(name);
}
const deleteSquadNow = (squad, chats, shown, keep) => sendSquad("/squads/delete",
  {squad: squad.name, sessions: chats, keep_commands: keep, schedules: shown},
  chats ? squad.made : []);

/* the leader leaves: a member or a new session leads the rest, or the squad goes.
   With erase its chat is deleted too, as the owner's × asked */
async function leaderOut(squad, erase){
  const who = threadTitle(squad.leader);
  const leader = await endingSchedules(erase ? [squad.leader] : []);
  /* an erased leader's chat is named in the body, its schedules with it; the box
     names the made chats the squad delete takes */
  const made = erase ? squad.made.filter((tk) => tk !== squad.leader) : squad.made;
  const ending = await endingSchedules(made);
  if (!leader || !ending) return;
  const title = erase ? `Delete \u201c${who}\u201d?`
    : `Take \u201c${who}\u201d out of ${squad.name}?`;
  const body = [`${who} leads ${squad.name}. Choose what happens next.`,
    erase ? comesBack(squad.leader) : "", leader.wakes].filter(Boolean).join("\n");
  const a = await askSquad(title, body, "leader", squad.members, ending.wakes);
  if (!a) return;
  /* the commands of every chat this asks to delete, asked once before anything changes */
  const taken = a.how === "delete" && a.chats;
  const threads = [...(erase ? [squad.leader] : []), ...(taken ? made : [])];
  const got = taken ? bothSchedules(leader, ending) : leader;
  const keep = await askCommands(got, threads, title);
  if (keep === null) return;
  const refusal = a.how === "delete" ? await deleteSquadNow(squad, a.chats, got.ids, keep)
    : await sendSquad("/squads/leader", {squad: squad.name, leaving: true,
      session: a.how === "create" ? a.name : a.member,
      model: a.model, effort: a.effort});
  if (refusal === SCHEDULES_CHANGED)  /* nothing changed: ask it all again */
    return erase ? delBuf(squad.leader) : doMove(squad.leader, {out: true});
  if (!refusal && erase) await eraseChat(squad.leader, got.ids, keep);
}

/* two answers of endingSchedules() as one */
const bothSchedules = (a, b) => ({
  wakes: [a.wakes, b.wakes].filter(Boolean).join("\n"),
  commands: [a.commands, b.commands].filter(Boolean).join("\n"),
  ids: {...a.ids, ...b.ids}});
