/* The open chat's model, effort and room, at the message box: two buttons, each with a
   popover. The server's `composer` frame says what they show, and the settings panel's
   own lines about them come from the same one. */
const cbar = el("cbar"), modelButton = el("mbtn"), roomButton = el("rbtn");
const modelMenu = el("mm"), roomPop = el("rm"), stopButton = el("stopbtn");
let stopPressed = 0;
stopButton.onclick = async () => {
  /* the second press of a double click must not reach the turn queued behind */
  if (Date.now() - stopPressed < 600) return;
  stopPressed = Date.now();
  if (!TOUCH) input.focus();  /* the button goes with the turn */
  const refused = await postJSON("/stop", {thread: state.current, turn: runningTurn});
  if (refused) notice(refused, "bad");
};
let boxState = null;      /* the open chat's last `composer` frame */
let changedLater = false; /* a change the reply being written does not have */
const shortening = new Set();  /* the chats being shortened from here */

/* another chat is opening: nothing of the last one may show on it */
function resetBox(tk){
  boxState = null; changedLater = false; otherFor = null;
  modelMenu.hidePopover(); roomPop.hidePopover();
  resetRuns(); drawBox();
  if (sessionOf(tk)?.draft) readDefaults(tk);
}
/* a chat not yet stored has no frame: it will run on the defaults */
async function readDefaults(tk){
  const page = await getJSON("/profiles");
  if (!page || state.current !== tk || !sessionOf(tk)?.draft) return;
  const {model, effort_now, effort_source, effort_sent} = page.draft;
  boxState = {draft: true, profile: null, default_profile: page.default,
    profiles: page.profiles.map((p) => p.name), model: null, effort: null, default_model: model,
    running: model, spent: false, effort_now, effort_sent,
    effort_source, models: [], room: null, finished: false};
  drawBox();
}

/* what a reply being written would lack, and what the pickers show */
const tuned = (f) => JSON.stringify([f.model, f.effort, f.default_model, f.profile_effort]);
const shown = (f) => JSON.stringify([tuned(f), f.profile, f.profiles, f.default_profile,
  f.profile_limit, f.autocompact]);
/* a split read for a total since dropped, or under another limit, is not this one's */
const outgrown = (was, now) => !was || !now || now.used < was.used || now.limit !== was.limit;
function onComposer(f){
  const was = boxState;
  boxState = f;
  const retuned = !!was && tuned(was) !== tuned(f);
  if (retuned && isWorking()) changedLater = true;
  const repicked = !!was && shown(was) !== shown(f);
  if (repicked) otherFor = null;
  /* before the redraw: it drops the old split at once */
  if (was && outgrown(was.room, f.room) && roomPop.matches(":popover-open")) readSplit();
  drawBox();
  /* the panel's choices are read apart from this: changed elsewhere, they are read again */
  if (repicked || (was && was.room?.limit !== f.room?.limit)) loadPanel(true);
}
function turnChanged(){
  if (!isWorking()) changedLater = false;
  stopButton.hidden = !isWorking();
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
  meter.firstElementChild.style.width = `${left === null ? 0 : 100 - left}%`;  /* used */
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
  /* placed again: a redraw can change its height, and it hangs from its button */
  if (roomPop.matches(":popover-open")){ drawRoom(); placeAt(roomPop, roomButton); }
}

/* what the settings panel says of the same */
function drawPanelLines(){
  const f = boxState;
  el("pol-runs").textContent = f ? chatRuns({model: modelLine(f).name, follows: !f.model,
    profile: !!f.profile, effort: f.effort_now, source: f.effort_source, sent: f.effort_sent})
    + (f.spent ? "\nThe spending budget is spent." : "") : "";
  el("cp-room").textContent = !f || boxFinished() ? ""
    : f.room ? `${roomWords(roomLeft(f.room))}. ${roomSizes(f.room)}` : `${roomWords(null)}.`;
}

/* ---- the profile picker, here and in the settings panel ---- */
let otherFor = null;  /* the chat "Other model\u2026" was picked in, until it has a model */
const choosingModel = () => otherFor === state.current;
/* fills a picker with a chat's choices; `chat` as profileChoices takes it */
function fillProfiles(select, chat){
  /* a choice still being made by keys stays */
  const held = select.dataset.pending === state.current ? select.value : null;
  select.replaceChildren(...profileChoices(chat).map(([value, words]) =>
    new Option(words, value)));
  select.value = held ?? (choosingModel() ? OTHER_MODEL : profilePicked(chat));
}
/* A closed select fires `change` for every arrow key that passes over a choice (Linux,
   Windows), so one made by keys waits for Enter or for the focus to leave. */
function onChosen(select, choose){
  let byKey = false, before = null;
  const waiting = () => select.dataset.pending !== undefined;
  const settle = () => {
    const thread = select.dataset.pending;
    if (thread === undefined) return;
    delete select.dataset.pending;
    if (thread === state.current) choose(select.value);
  };
  select.addEventListener("keydown", (e) => {
    /* with nothing waiting, Enter is the select's own: it opens the list */
    if (e.key === "Enter" && waiting()){ e.preventDefault(); return settle(); }
    if (e.key === "Escape" && waiting()){
      delete select.dataset.pending; select.value = before; return;
    }
    if (!waiting()) before = select.value;
    /* the key's own `change` comes before the timer; one from the open list does not */
    byKey = true; setTimeout(() => { byKey = false; });
  });
  select.addEventListener("change", () => {
    if (byKey) select.dataset.pending = state.current;
    else { delete select.dataset.pending; choose(select.value); }
  });
  /* after the focus has landed, so that a redraw can keep it there */
  select.addEventListener("blur", () => setTimeout(settle));
}
/* what a pick sends to /settings/profile; null when nothing is to be saved: "Other
   model\u2026" waits for its model, and what the chat already has stays */
function profilePick(value, chat){
  otherFor = value === OTHER_MODEL ? state.current : null;
  return otherFor || value === profilePicked(chat) ? null
    : {profile: value.slice(PROFILE.length)};
}
/* the route and body of a model choice: one made for "Other model\u2026" leaves the profile */
function modelChange(model){
  if (!choosingModel() || !model) return ["model", {model}];
  otherFor = null; return ["profile", {profile: "", model}];
}

/* ---- the model and effort menu ---- */
/* a saved change comes back in the next frame; a refused one is taken off the menu */
async function tune(path, body){
  const reason = await postJSON("/settings/" + path, {thread: state.current, ...body});
  if (!reason) return;
  notice(`Not saved: ${reason}`, "bad");
  delete modelMenu.dataset.drawn; drawMenu();
}
function radio(what, value, now){
  const input = make("input");
  Object.assign(input, {type: "radio", name: "mm-" + what, value, checked: value === now,
    onchange: () => tune(...what === "model" ? modelChange(value)
      : ["effort", {effort: value}])});
  input.dataset.key = `${what}=${value}`; return input;
}
function modelRow(value, label, ...notes){
  const row = make("label", "mm-row"), words = span("mm-words");
  const note = notes.filter(Boolean).join(" ");
  words.append(span(null, label), ...note ? [make("small", null, note)] : []);
  row.append(radio("model", value, choosingModel() ? null : boxState.model ?? ""), words);
  return row;
}
const fieldsetOf = (legend, ...parts) => {
  const set = make("fieldset"); set.append(make("legend", null, legend), ...parts); return set;
};
const modelNotes = (m) => [m && !m.effort && "No effort levels.",
  m && !m.fits && "Too little room: chief would shorten the chat first."];

function drawMenu(){
  const f = boxState;
  /* not drawn again under a choice still being made by keys */
  if (!f || modelMenu.querySelector("[data-pending]")) return;
  if (f.draft) return modelMenu.replaceChildren(make("p", null,
    "This chat\u2019s model and effort can be changed after its first message."));
  const writing = isWorking();
  const drawn = JSON.stringify([shown(f), f.models, f.running, f.spent, f.effort_sent, writing,
    choosingModel()]);
  if (modelMenu.dataset.drawn === drawn && modelMenu.childElementCount) return;
  modelMenu.dataset.drawn = drawn;
  const at = modelMenu.contains(document.activeElement) && document.activeElement.dataset.key;
  const pick = make("select"); pick.dataset.key = "profile";
  pick.setAttribute("aria-label", "Profile"); fillProfiles(pick, f);
  onChosen(pick, (value) => {
    const body = profilePick(value, boxState);
    if (body) return tune("profile", body);
    drawMenu(); drawPanel();
  });
  const usual = f.profile ? `From ${f.profile}` : "Default";
  const models = fieldsetOf("Model for this chat",
    ...choosingModel() ? [] : [modelRow("", `${usual} (${f.default_model})`,
      `Changes when the ${f.profile ? "profile" : "default"} does.`,
      ...modelNotes(f.models.find((m) => m.name === f.default_model)))],
    ...f.models.map((m) => modelRow(m.name, m.name, ...modelNotes(m))));
  const name = modelLine(f).name, levels = make("div", "set-states");
  const efforts = ["", ...EFFORTS];
  const unset = f.profile && f.profile_effort ? `From ${f.profile}` : "Default";
  if (f.effort && !efforts.includes(f.effort)) efforts.push(f.effort);
  levels.append(...efforts.map((level) => {
    const item = make("label", "set-state");
    item.append(radio("effort", level, f.effort ?? ""),
      span(null, level ? capital(level) : unset));
    return item;
  }));
  modelMenu.replaceChildren(fieldsetOf("Profile", pick), models,
    fieldsetOf("Effort", f.effort_sent ? levels
      : make("p", "quiet", `${name} has no effort levels.`)),
    ...f.spent ? [make("p", "mm-foot", f.running
      ? `The spending budget is spent, so replies run on ${f.running}.`
      : "The spending budget is spent, so no reply can run.")] : [],
    make("p", "mm-foot", writing ? "The reply being written keeps what it started with. "
      + "A change counts from the next one." : "A change counts from the next reply."));
  /* a row the redraw left out gives its focus to the first model */
  if (at) (modelMenu.querySelector(`[data-key="${CSS.escape(at)}"]`)
    ?? modelMenu.querySelector("input"))?.focus();
}

/* ---- the room's details ---- */
let split = null;  /* {thread, parts}: what fills the chat, asked for as the popup opens */
async function readSplit(){
  const thread = state.current, asked = split = {thread, parts: null};
  if (!boxState?.room) return;
  const page = await getJSON("/context?thread=" + encodeURIComponent(thread));
  /* late for a popup closed or opened again since; with no answer it shows the plain bar */
  if (split !== asked || state.current !== thread || !roomPop.matches(":popover-open")) return;
  asked.parts = page?.parts;
  drawRoom(); placeAt(roomPop, roomButton);
}

const partSize = (part) => `about ${shortTokens(part.tokens)} tokens`;
/* the bar of parts, the list under it, and the label of the one pointed at */
function partsView(parts, limit, low){
  const view = make("div", "parts"), bar = make("div", "parts-bar" + (low ? " low" : ""));
  const list = make("ul", "parts-list"), slot = make("div", "tip-slot");
  const tip = make("p", "part-tip");
  bar.setAttribute("role", "group"); bar.setAttribute("aria-label", "What fills this chat");
  tip.hidden = true; tip.setAttribute("aria-hidden", "true");
  const pick = (part) => {
    view.classList.toggle("picked", !!part);
    for (const node of view.querySelectorAll("[data-part]"))
      node.classList.toggle("on", node.dataset.part === part?.key);
    tip.hidden = !part;
    tip.textContent = part ? `${part.name}: ${partSize(part)}` : "";
  };
  const focused = () => parts.find((p) => p.key === document.activeElement?.dataset.part);
  const pointed = (node, part) => {
    node.dataset.part = part.key;
    node.onpointerenter = () => pick(part);
    node.onpointerleave = () => pick(focused());
    return node;
  };
  bar.append(...parts.map((part) => {
    const piece = pointed(span("part"), part);
    piece.style.flexBasis = `${100 * part.tokens / limit}%`;
    piece.tabIndex = 0; piece.dataset.key = "part-" + part.key;
    piece.setAttribute("role", "img");
    piece.setAttribute("aria-label", `${part.name}: ${partSize(part)}`);
    piece.onfocus = () => pick(part);
    piece.onblur = () => pick(null);
    return piece;
  }));
  list.append(...[...parts].sort((a, b) => b.tokens - a.tokens).map((part) => {
    const line = pointed(make("li"), part), dot = span("dot");
    dot.setAttribute("aria-hidden", "true");
    line.append(dot, span("name", part.name), span("size", partSize(part)));
    return line;
  }));
  slot.append(tip); view.append(bar, list, slot);
  return view;
}
function drawRoom(){
  const f = boxState;
  if (!f) return;
  const left = roomLeft(f.room), busy = shortening.has(state.current), writing = isWorking();
  const low = left !== null && left <= SOON;
  const head = make("h2", low ? "low" : null, busy ? "Shortening\u2026" : roomWords(left));
  head.id = "room-head";
  if (left === null) return roomPop.replaceChildren(head,
    make("p", null, "Chief knows how long this chat is after its first reply."));
  const at = roomPop.contains(document.activeElement) && document.activeElement.dataset.key;
  delete roomPop.dataset.key;
  const parts = roomParts(split?.thread === state.current && split.parts, f.room.used);
  let filled;
  if (parts.length) filled = [partsView(parts, f.room.limit, low)];
  else {
    const meter = span("meter"); meter.append(make("i"));
    meter.setAttribute("aria-hidden", "true"); paintMeter(meter, left);
    filled = [meter];
  }
  const change = make("button", "link", "Change when it shortens");
  change.type = "button"; change.dataset.key = "change";
  change.onclick = () => { roomPop.hidePopover(); openPanel(limitBox); };
  const shorten = make("button", "box", busy ? "Shortening\u2026" : "Shorten now");
  shorten.type = "button"; shorten.dataset.key = "shorten";
  shorten.disabled = busy || writing; shorten.onclick = shortenNow;
  const sizes = make("p", "small quiet", roomSizes(f.room) + " "); sizes.append(change);
  roomPop.replaceChildren(head, ...filled,
    make("p", null, (left === 0 ? "Chief shortens this chat before its next reply."
      : "When the room runs out, chief shortens this chat by itself.")
      + " The older part becomes a short summary. The newest messages stay word for word."),
    sizes,
    ...runs.length ? [make("p", "small quiet", "Subagents have room of their own. What "
      + "they use doesn\u2019t count here; only their answers do.")] : [],
    shorten,
    ...writing ? [make("p", "small quiet", "You can shorten once this reply is written.")] : []);
  /* a reply starting disables "Shorten now": the focus stays in here all the same */
  if (!at) return;
  const same = roomPop.querySelector(`[data-key="${at}"]:not(:disabled)`);
  if (same) return same.focus();
  if (!at.startsWith("part-")) return change.focus();
  /* a part gone with the old split: the popup holds its place until a redraw has it */
  roomPop.dataset.key = at; roomPop.focus();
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
  /* "Working" may not have ended yet here: only a reply being written holds this off */
  else if (state.current === thread && !live) resync(thread, true);
}

/* under its button, or above it where there is no room; on a phone the sheet stays put */
function placeAt(pop, button){
  if (phone.matches) return pop.removeAttribute("style");
  const r = button.getBoundingClientRect(), below = r.bottom + 6;
  placePopover(pop, r.left,
    below + pop.offsetHeight > innerHeight ? r.top - pop.offsetHeight - 6 : below);
}

/* each popover opens by its button, which the browser ties it to: a press outside or
   Escape closes it, and the focus goes back. On a phone it is a sheet at the bottom
   (composer.css) */
for (const [pop, button, draw, first] of [
  [modelMenu, modelButton, drawMenu, "select"],
  [roomPop, roomButton, drawRoom, ".box:not(:disabled)"]]){
  pop.addEventListener("beforetoggle", (e) => {
    const opening = e.newState === "open";
    button.setAttribute("aria-expanded", String(opening));
    if (!opening){
      if (pop === modelMenu && otherFor){ otherFor = null; drawPanel(); }
      return;
    }
    if (pop === roomPop) readSplit();
    delete pop.dataset.drawn; draw();
    /* once it is shown, and before it is painted, so it never shows out of place */
    requestAnimationFrame(() => {
      placeAt(pop, button);
      (pop.querySelector(first) || pop).focus();
    });
  });
}
