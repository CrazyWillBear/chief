/* the sidebar's menus, a squad's requests, and the dialog that asks for a new session,
   a deleted squad, or a leader's successor */
const sqDialog = el("squad-ask"), sqForm = el("sq-form");

/* a squad request: a refusal's text is shown, as is what a success has to say, unless
   `onText` takes it; the chats the server deleted, of those it may have (`gone`), leave
   the page. The sidebar then reloads, so it shows what stayed. True when it went
   through */
async function sendSquad(path, body, gone = [], onText = notice){
  const reason = await postJSON(path, body, onText);
  if (reason) notice(reason, "bad");
  gone = await unlisted(gone);  /* a guarded or busy one stayed */
  gone.forEach((tk) => forgetChat(tk));
  await loadSessions(); return !reason;
}

/* those of the threads the server no longer lists; none when it can't be asked */
async function unlisted(threads){
  const listed = threads.length ? await getJSON("/sessions") : null;
  return listed ? threads.filter((tk) => !listed.some((s) => s.thread === tk)) : [];
}

/* Main is never deleted, so its guard only says who may clear it */
function guardLabel(tk, shielded){
  if (tk === "web:main")
    return shielded ? "Unguard: agents can clear it too, with your OK"
      : "Guard: only you can clear it";
  return shielded ? "Unguard: you and agents can delete or clear it again"
    : "Guard: it can't be deleted, and only you can clear it";
}

/* the row menu: the chat's own actions, then "Move…" and every squad move a drag makes.
   The moves are one per chat, so they would push the rest out of sight */
function openRowMenu(tk, anchor){
  const home = squadOf(state.squads, tk), moves = [], view = arrangement();
  const dropAt = (to) => async () => {
    closeDrawer();  /* on a narrow screen the drawer would cover a dialog's outcome */
    await doDrop(dropOn(view, {thread: tk}, to, .5));
  };
  const done = finishedOf(tk), s = sessionOf(tk) || done;
  const member = !!home && home.leader !== tk;
  /* a finished chat is only read: it moves nowhere */
  if (!done && !s.draft) {
    moves.push([MOVE_LABEL, () => startMove({thread: tk}, rowOf[tk])]);
    if (home) moves.push([`Take out of ${home.name}`, dropAt({out: true})]);
    else {
      for (const g of state.squads) moves.push([`Add to ${g.name}`, dropAt({squad: g.name})]);
      for (const x of state.sessions)
        if (x.thread !== tk && !x.draft && !squadOf(state.squads, x.thread))
          moves.push([`Join a new squad led by ${threadTitle(x.thread)}`,
            dropAt({thread: x.thread})]);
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
  items.push(...moves);
  if (!done && deletable(s) && !s.draft)
    items.splice(own || items.length, 0, ["Delete chat", () => delBuf(tk)]);
  /* a touch screen can't hover the row's icon for its words */
  const touch = matchMedia("(hover: none)").matches;
  showMenu(anchor, items, touch && !done ? statusLine(statusOf[tk]) : "");
}

const MOVE_LABEL = "Move\u2026";
/* a squad header's buttons, which a touch screen has no hover to show, and its move */
const openSquadMenu = (name, anchor) => showMenu(anchor, [
  [`New session in ${name}`, () => newInSquad(name)],
  [MOVE_LABEL, () => startMove({squad: name}, headOf[name])],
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
function askSquad(title, body, mode, members = []){
  el("sq-title").textContent = title; el("sq-body").textContent = body;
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

/* the squad goes; its chats stay unless the owner ticks the box for the made ones */
async function deleteSquad(name){
  const squad = state.squads.find((g) => g.name === name);
  const a = await askSquad(`Delete squad ${name}?`,
    "Its chats stay, unless you tick the box for the ones made for it. "
      + "The squad's Instructions.md is deleted with it.", "delete");
  if (a) await deleteSquadNow(squad, a.chats);
}
const deleteSquadNow = (squad, chats) => sendSquad("/squads/delete",
  {squad: squad.name, sessions: chats}, chats ? squad.made : []);

/* the leader leaves: a member or a new session leads the rest, or the squad goes.
   With erase its chat is deleted too, as the owner's × asked. True once it has left */
async function leaderOut(squad, erase){
  const who = threadTitle(squad.leader);
  const a = await askSquad(
    erase ? `Delete \u201c${who}\u201d?`
      : `Take \u201c${who}\u201d out of ${squad.name}?`,
    `${who} leads ${squad.name}. Choose what happens next.`
      + (erase ? comesBack(squad.leader) : ""), "leader", squad.members);
  if (!a) return false;
  const done = a.how === "delete" ? await deleteSquadNow(squad, a.chats)
    : await sendSquad("/squads/leader", {squad: squad.name, leaving: true,
      session: a.how === "create" ? a.name : a.member,
      model: a.model, effort: a.effort});
  if (done && erase) await eraseChat(squad.leader);
  return done;
}
