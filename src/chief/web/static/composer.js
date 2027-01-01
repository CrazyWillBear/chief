/* The open chat's model, effort and room, at the message box: two buttons, each with a
   popover. The server's `composer` frame says what they show, and the settings panel's
   own lines about them come from the same one. */
const cbar = el("cbar"), modelButton = el("mbtn"), roomButton = el("rbtn");
const modelMenu = el("mm"), roomPop = el("rm");
let boxState = null;      /* the open chat's last `composer` frame */
let changedLater = false; /* a change the reply being written does not have */
const shortening = new Set();  /* the chats being shortened from here */

/* another chat is opening: nothing of the last one may show on it */
function resetBox(tk){
  boxState = null; changedLater = false;
  modelMenu.hidePopover(); roomPop.hidePopover();
  resetRuns(); drawBox();
  if (sessionOf(tk)?.draft) readDefaults(tk);
}
/* a chat not yet stored has no frame: it will run on the defaults */
async function readDefaults(tk){
  const page = await getJSON("/general");
  if (!page || state.current !== tk || !sessionOf(tk)?.draft) return;
  const {model, effort} = page;
  boxState = {draft: true, model: null, effort: null, default_model: model.value,
    running: model.value, spent: false, effort_now: effort.now, effort_sent: effort.sent,
    effort_source: effort.source, models: [], room: null, finished: false};
  drawBox();
}

const tuned = (f) => JSON.stringify([f.model, f.effort, f.default_model]);
function onComposer(f){
  const was = boxState;
  boxState = f;
  const retuned = !!was && tuned(was) !== tuned(f);
  if (retuned && isWorking()) changedLater = true;
  drawBox();
  /* the panel's choices are read apart from this: changed elsewhere, they are read again */
  if (retuned || (was && was.room?.limit !== f.room?.limit)) loadPanel(true);
}
function turnChanged(){
  if (!isWorking()) changedLater = false;
  drawBox();
}

/* the controls sit in the message box; under a chat that can only be read, in its place.
   Moved only when they must be, as a move drops the focus */
function placeBox(readOnly){
  if (readOnly === (cbar.parentElement === el("f")))
    readOnly ? el("sp-wakes").before(cbar) : el("f").append(cbar);
  drawBox();
}

function paintMeter(meter, left){
  meter.classList.toggle("low", left !== null && left <= SOON);
  meter.classList.toggle("unknown", left === null);
  meter.firstElementChild.style.width = `${left ?? 0}%`;
}
const roomSizes = ({used, limit}) =>
  `About ${shortTokens(used)} now. Shortens at ${shortTokens(limit)}.`;

/* a chat that finishes while it is open gets no new frame, but the page's list says so */
const boxFinished = () => !!finishedOf(state.current) || !!boxState?.finished;

function drawBox(){
  const f = boxState, finished = boxFinished();
  cbar.hidden = finished;
  cbar.classList.toggle("waiting", !f);  /* it keeps its room until the frame is here */
  el("finished-model").textContent = f && finished
    ? `It used ${modelLine(f).name}, ${effortWords(f)}.` : "";
  drawPanelLines(); drawRuns();
  if (!f) return;
  const {name, line} = modelLine(f, changedLater);
  modelButton.querySelector(".l1").textContent = modelButton.title = name;
  modelButton.querySelector(".l2").textContent = line;
  modelButton.setAttribute("aria-label", `Model and effort: ${name}. ${line}. Change`);
  const left = roomLeft(f.room), busy = shortening.has(state.current);
  const head = busy ? "Shortening\u2026" : left === null ? roomWords(left) : `${left}% room left`;
  roomButton.querySelector(".l1").textContent = head;
  paintMeter(roomButton.querySelector(".meter"), left);
  roomButton.querySelector(".soon").textContent =
    !busy && left !== null && left <= SOON ? "Shortens soon" : "";
  roomButton.setAttribute("aria-label", `${busy ? head : roomWords(left)}. Details`);
  if (modelMenu.matches(":popover-open")) drawMenu();
  if (roomPop.matches(":popover-open")) drawRoom();
}

/* what the settings panel says of the same */
function drawPanelLines(){
  const f = boxState;
  el("pol-runs").textContent = f ? chatRuns({model: modelLine(f).name, follows: !f.model,
    effort: f.effort_now, source: f.effort_source, sent: f.effort_sent})
    + (f.spent ? "\nThe spending budget is spent." : "") : "";
  el("cp-room").textContent = !f || boxFinished() ? ""
    : f.room ? `${roomWords(roomLeft(f.room))}. ${roomSizes(f.room)}` : `${roomWords(null)}.`;
}

/* ---- the model and effort menu ---- */
/* a saved change comes back in the next frame; a refused one is taken off the menu */
async function tune(what, value){
  const reason = await postJSON("/settings/" + what, {thread: state.current, [what]: value});
  if (!reason) return;
  notice(`Not saved: ${reason}`, "bad");
  delete modelMenu.dataset.drawn; drawMenu();
}
function radio(what, value, now){
  const input = make("input");
  Object.assign(input, {type: "radio", name: "mm-" + what, value, checked: value === now,
    onchange: () => tune(what, value)});
  input.dataset.key = `${what}=${value}`; return input;
}
function modelRow(value, label, ...notes){
  const row = make("label", "mm-row"), words = span("mm-words");
  const note = notes.filter(Boolean).join(" ");
  words.append(span(null, label), ...note ? [make("small", null, note)] : []);
  row.append(radio("model", value, boxState.model ?? ""), words); return row;
}
const fieldsetOf = (legend, ...parts) => {
  const set = make("fieldset"); set.append(make("legend", null, legend), ...parts); return set;
};
const modelNotes = (m) => [m && !m.effort && "No effort levels.",
  m && !m.fits && "Too little room: chief would shorten the chat first."];

function drawMenu(){
  const f = boxState;
  if (!f) return;
  if (f.draft) return modelMenu.replaceChildren(make("p", null,
    "This chat\u2019s model and effort can be changed after its first message."));
  const writing = isWorking();
  const drawn = JSON.stringify([tuned(f), f.models, f.running, f.spent, f.effort_sent, writing]);
  if (modelMenu.dataset.drawn === drawn && modelMenu.childElementCount) return;
  modelMenu.dataset.drawn = drawn;
  const at = modelMenu.contains(document.activeElement) && document.activeElement.dataset.key;
  const models = fieldsetOf("Model for this chat",
    modelRow("", `Default (${f.default_model})`, "Changes when the default does.",
      ...modelNotes(f.models.find((m) => m.name === f.default_model))),
    ...f.models.map((m) => modelRow(m.name, m.name, ...modelNotes(m))));
  const name = modelLine(f).name, levels = make("div", "set-states");
  const efforts = ["", ...EFFORTS];
  if (f.effort && !efforts.includes(f.effort)) efforts.push(f.effort);
  levels.append(...efforts.map((level) => {
    const item = make("label", "set-state");
    item.append(radio("effort", level, f.effort ?? ""),
      span(null, level ? capital(level) : "Default"));
    return item;
  }));
  modelMenu.replaceChildren(models,
    fieldsetOf("Effort", f.effort_sent ? levels
      : make("p", "quiet", `${name} has no effort levels.`)),
    ...f.spent ? [make("p", "mm-foot", f.running
      ? `The spending budget is spent, so replies run on ${f.running}.`
      : "The spending budget is spent, so no reply can run.")] : [],
    make("p", "mm-foot", writing ? "The reply being written keeps what it started with. "
      + "A change counts from the next one." : "A change counts from the next reply."));
  if (at) modelMenu.querySelector(`[data-key="${CSS.escape(at)}"]`)?.focus();
}

/* ---- the room's details ---- */
function drawRoom(){
  const f = boxState;
  if (!f) return;
  const left = roomLeft(f.room), busy = shortening.has(state.current), writing = isWorking();
  const head = make("h2", null, busy ? "Shortening\u2026" : roomWords(left));
  head.id = "room-head";
  if (left === null) return roomPop.replaceChildren(head,
    make("p", null, "Chief knows how long this chat is after its first reply."));
  const at = roomPop.contains(document.activeElement) && document.activeElement.dataset.key;
  const meter = span("meter"); meter.append(make("i")); meter.setAttribute("aria-hidden", "true");
  paintMeter(meter, left);
  const change = make("button", "link", "Change when it shortens");
  change.type = "button"; change.dataset.key = "change";
  change.onclick = () => { roomPop.hidePopover(); openPanel(limitBox); };
  const shorten = make("button", "box", busy ? "Shortening\u2026" : "Shorten now");
  shorten.type = "button"; shorten.dataset.key = "shorten";
  shorten.disabled = busy || writing; shorten.onclick = shortenNow;
  const sizes = make("p", "small quiet", roomSizes(f.room) + " "); sizes.append(change);
  roomPop.replaceChildren(head, meter,
    make("p", null, (left === 0 ? "Chief shortens this chat before its next reply."
      : "When the room runs out, chief shortens this chat by itself.")
      + " The older part becomes a short summary. The newest messages stay word for word."),
    sizes,
    ...runs.length ? [make("p", "small quiet", "Subagents have room of their own. What "
      + "they use doesn\u2019t count here; only their answers do.")] : [],
    shorten,
    ...writing ? [make("p", "small quiet", "You can shorten once this reply is written.")] : []);
  /* a reply starting disables "Shorten now": the focus stays in here all the same */
  if (at) (roomPop.querySelector(`[data-key="${at}"]:not(:disabled)`) || change).focus();
}

async function shortenNow(){
  const thread = state.current;
  roomPop.hidePopover();
  if (!await ask("Shorten this chat now?", "The older messages become a short summary that "
    + "chief keeps. They leave this chat for good. The newest messages stay.",
  "Shorten now", null, "Keep everything")) return;
  shortening.add(thread); drawBox();
  /* the answer can come after another chat is open: then it says which it is about */
  const told = (text, kind) => notice(
    state.current === thread ? text : `${threadTitle(thread)}: ${text}`, kind);
  const reason = await postJSON("/settings/compact", {thread}, (said) => told(said));
  shortening.delete(thread); drawBox();
  if (reason) told(`Not shortened: ${reason}`, "bad");
  else if (state.current === thread && !isWorking()) resync(thread, true);
}

/* each popover opens by its button, which the browser ties it to: a press outside or
   Escape closes it, and the focus goes back. On a phone it is a sheet at the bottom
   (composer.css) */
for (const [pop, button, draw, first] of [
  [modelMenu, modelButton, drawMenu, "input:checked"],
  [roomPop, roomButton, drawRoom, ".box:not(:disabled)"]]){
  pop.addEventListener("beforetoggle", (e) => {
    const opening = e.newState === "open";
    button.setAttribute("aria-expanded", String(opening));
    if (!opening) return;
    delete pop.dataset.drawn; draw();
    /* once it is shown, and before it is painted, so it never shows out of place */
    requestAnimationFrame(() => {
      if (phone.matches) pop.removeAttribute("style");
      else {
        const r = button.getBoundingClientRect(), below = r.bottom + 6;
        placePopover(pop, r.left, below + pop.offsetHeight > innerHeight
          ? r.top - pop.offsetHeight - 6 : below);
      }
      (pop.querySelector(first) || pop).focus();
    });
  });
}
