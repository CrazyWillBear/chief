/* arranging the sidebar: dragging a row by mouse or finger, "Move…" by keyboard, and
   sending what a drop asks for. What a place does is arrange_pure.js's to say */
const navEl = el("buffers"), dragout = el("dragout"), label = el("draglabel");
const labelWords = el("drag-words"), moveBar = el("movebar");

/* ms on a box before it takes effect, ms a finger holds a row before it moves, px a
   mouse goes before it is a drag, px a finger may drift in its hold, and px from the
   list's edge where a drag scrolls it */
const BOX_MS = 350, HOLD_MS = 400, DRAG_PX = 5, DRIFT_PX = 10, EDGE_PX = 36;

const arrangement = () => ({sessions: state.sessions, squads: state.squads,
  order: state.order, mine: state.view === "mine", problems: state.problems,
  folded: [...folded], proxied: state.proxied, outside: state.outside});
const rowTitle = (row) => row.squad ?? threadTitle(row.thread);

/* ---- carrying out a drop ---- */
const isSquadKey = (key) => /^\d+@\d{4}-/.test(key);
/* says which of these chats or squads is gone, if one is: another tab may have deleted
   it since the drop was worked out, and a request naming it would make it anew */
function goneWords(keys){
  const key = keys.find((k) => !sessionOf(k) && !state.squads.some((g) => g.key === k));
  return key && `${isSquadKey(key) ? "That squad" : threadTitle(key)} is gone, `
    + "so nothing was changed";
}
const NAMED = {move: ["key"], create: ["leader", "member"], add: ["session"]};

async function doDrop(drop){
  const gone = goneWords((NAMED[drop.kind] || []).map((field) => drop[field]));
  if (gone){ notice(gone, "bad"); return; }
  if (drop.kind === "move") return moveRow(drop);
  if (drop.kind === "place") return placeMember(drop);
  if (drop.kind === "out") return takeOutOf(drop);
  return joinSquad(drop);
}

/* a chat or squad goes to a place in My order; `shown` is every key as the owner saw
   them when dropping it. True when it went through; `done` then gets the order before
   and after */
async function sendMove({key, before, pinned, shown}, done = () => {}){
  const body = {key, before, pinned, shown};
  const reason = await postJSON("/order", body, (text) => {
    const change = JSON.parse(text);
    showOrder(change.now, key, pinned); done(change);
  });
  if (reason) notice(reason, "bad");
  return !reason;
}

async function moveRow({key, before, pinned}){
  const view = state.view, title = rowTitle({thread: key,
    squad: state.squads.find((g) => g.key === key)?.name});
  let change;
  const shown = shownKeys(arrangement());
  if (!await sendMove({key, before, pinned, shown}, (made) => { change = made; }))
    return;
  setView("mine");
  notice(`Moved ${title}.`, "", async () => {
    const back = pinned === undefined ? undefined : !pinned;
    const reason = await postJSON("/order/undo", {key, ...change, pinned: back});
    if (reason){ notice(`Not undone: ${reason}.`, "bad"); return; }
    showOrder(change.was, key, back); setView(view);
  });
}

/* the squad with this key as it is now, if the chat is still in it; else says so. It
   may have changed since the drop was worked out, as the list holds still under a move */
function homeNow(key, session){
  const home = squadOf(state.squads, session);
  if (home && home.key === key) return home;
  notice(`${threadTitle(session)} is no longer in that squad.`, "bad");
  return null;
}

/* whether a chat may leave its squad: the last member asks first, as the squad goes
   with it */
const mayLeave = async (squad, session) =>
  squad.leader === session || squad.members.length > 1 || await ask(
    `Take \u201c${threadTitle(session)}\u201d out of ${squad.name}?`,
    "It is the last member, so the squad is deleted, with its group chat, its tasks "
      + "and its Instructions.md. Its chats stay.", "Take out");

async function placeMember({squad, session, before}){
  const home = homeNow(squad, session);
  if (!home) return;
  const {name, members} = home, was = members[members.indexOf(session) + 1] ?? null;
  if (await sendSquad("/squads/place", {squad: name, session, before})) return;
  notice(`Moved ${threadTitle(session)} in ${name}.`, "", async () => {
    const now = homeNow(squad, session);
    if (now) await sendSquad("/squads/place", {squad: now.name, session, before: was});
  });
}

/* a new squad, or one more in a squad. Joining drops the chat's proxy, so an undo
   sets it back */
async function joinSquad(drop){
  const who = drop.member ?? drop.session;
  const had = await getJSON(`/proxy?thread=${encodeURIComponent(who)}`);
  const body = drop.kind === "create" ? {leader: drop.leader, member: who}
    : {squad: drop.squad, session: who, before: drop.before};
  body.existing = true;  /* these chats are there: the server must not make one */
  let said = "";  /* what the server has to say of it, such as the proxy it dropped */
  if (await sendSquad(`/squads/${drop.kind}`, body, [], (text) => { said = text; }))
    return;
  const joined = squadOf(state.squads, who);
  const done = `${threadTitle(who)} joined ${joined?.name ?? "the squad"}.`;
  notice([done, said].filter(Boolean).join("\n"), "", async () => {
    const home = homeNow(joined?.key, who);
    /* a squad this join made goes without asking: that is the undo */
    if (!home || drop.kind === "add" && !await mayLeave(home, who)) return;
    if (await sendSquad("/squads/remove", {squad: home.name, session: who})) return;
    if (!had?.proxy) return;
    const reason = await postJSON("/proxy", {thread: who, proxy: had.proxy});
    if (reason) notice(`Out of the squad, but its proxy is not back: ${reason}.`, "bad");
  });
}

/* out of the squad, and in My order to the line it was dropped on. A leader leaving
   asks who leads next, and the last member asks first: its squad goes with it */
async function takeOutOf(drop){
  const {squad: key, session, line} = drop;
  const squad = homeNow(key, session);
  if (!squad) return;
  /* read now: leaving is news to the squad, which could rise before the move is sent,
     or it may go, and the line with it. A member has no key of its own yet */
  const shown = [...new Set([session, ...shownKeys(arrangement())])];
  if (!await mayLeave(squad, session)) return;
  const done = squad.leader === session
    ? await leaderOut(squad, false, () => takeOutOf(drop))
    : !await sendSquad("/squads/remove", {squad: squad.name, session});
  if (!done || !line || state.view !== "mine" || !sessionOf(session)) return;
  await sendMove({key: session, before: line.before, pinned: line.pinned, shown});
}

/* ---- showing where a drop would go ---- */
const markOf = ({mark}) => mark.out ? dragout
  : mark.squad ? headOf[mark.squad] : rowOf[mark.thread];
function clearMark(){
  for (const x of navEl.querySelectorAll("[data-drop]")) delete x.dataset.drop;
}
/* lights the line or box of one drop, and no other. A box waits until it is `ready` */
function lightMark(drop, ready){
  clearMark();
  const node = drop && markOf(drop);
  if (!node) return;
  const side = drop.mark.side ?? "box";
  node.dataset.drop = side !== "box" ? side : !ready ? "waiting"
    : drop.problem ? "no" : "ready";
}
function showLabel(text, refused, left, top){
  labelWords.textContent = text; label.classList.toggle("no", refused);
  label.hidden = false; placePopover(label, left, top);
}

/* the row being moved: {from, li, drop, ready}. While one is, the list holds still */
let moving = null;
function startMoving(from, li, more){
  moving = {from, li, drop: null, ready: false, ...more};
  li.classList.add("moving");
  dragout.hidden = !(from.thread && squadOf(state.squads, from.thread));
}
function stopMoving(){
  const was = moving;
  clearTimeout(was.boxTimer); cancelAnimationFrame(was.frame);
  moving = null; was.li.classList.remove("moving");
  clearMark(); label.hidden = moveBar.hidden = dragout.hidden = true;
  renderBuffers();  /* what came while it held still */
  return was;
}

/* ---- by mouse or finger ---- */
let press = null;  /* a pointer down on a row, which may become a drag */
let dragId = null;  /* the pointer that dragged, until it lifts: Escape ends only the drag */
const squadAt = (name) =>
  ({squad: name, key: state.squads.find((g) => g.name === name)?.key});
const rowAt = (li) => li.dataset.squad ? squadAt(li.dataset.squad)
  : {thread: li.dataset.thread};

function dropPress(){ clearTimeout(press?.timer); press = null; }

navEl.addEventListener("pointerdown", (e) => {
  const li = e.target.closest("#buflist li");
  if (!li || moving || !e.isPrimary || e.button || e.target.closest(".rowbtn")) return;
  if (sessionOf(li.dataset.thread)?.draft) return;
  dropPress();
  press = {li, id: e.pointerId, x: e.clientX, y: e.clientY,
    finger: e.pointerType !== "mouse"};
  if (press.finger) press.timer = setTimeout(startDrag, HOLD_MS);
});

function startDrag(){
  const {li, id, x, y, finger} = press;
  dropPress(); startMoving(rowAt(li), li, {id, x, y, finger}); dragId = id;
  aimDrag(); moving.frame = requestAnimationFrame(scrollList);
}

document.addEventListener("pointermove", (e) => {
  if (press?.id === e.pointerId){
    const gone = Math.hypot(e.clientX - press.x, e.clientY - press.y);
    if (!press.finger && gone > DRAG_PX) startDrag();
    else if (press.finger && gone > DRIFT_PX) dropPress();  /* it scrolls */
  }
  if (moving?.id !== e.pointerId) return;
  moving.x = e.clientX; moving.y = e.clientY; aimDrag();
});

/* what the pointer is over now, and the pause a box asks for */
function aimDrag(){
  const under = document.elementFromPoint(moving.x, moving.y);
  const li = under?.closest("#buflist li, #dragout");
  let drop = null;
  if (li){
    const r = li.getBoundingClientRect();
    const to = li === dragout ? {out: true} : rowAt(li);
    /* the rows hold still, so one of these may be on screen still and gone */
    const gone = goneWords([moving.from.thread ?? moving.from.key, to.thread]
      .filter(Boolean));
    drop = gone ? {problem: gone, mark: {...to, side: "box"}}
      : dropOn(arrangement(), moving.from, to, (moving.y - r.top) / r.height);
  }
  const place = JSON.stringify(drop?.mark);
  if (place !== moving.place){
    clearTimeout(moving.boxTimer);
    moving.place = place; moving.ready = !!drop && (drop.mark.side ?? "box") !== "box";
    if (drop && !moving.ready) moving.boxTimer = setTimeout(() => {
      moving.ready = true; lightMark(moving.drop, true);
    }, BOX_MS);
  }
  moving.drop = drop; lightMark(drop, moving.ready);
  /* above a finger, which would cover it */
  showLabel(drop?.problem ?? drop?.words ?? rowTitle(moving.from), !!drop?.problem,
    moving.x + 14, moving.y + (moving.finger ? -56 : 14));
}

/* near the list's top or bottom a drag scrolls it, faster the closer it gets */
function scrollList(){
  const list = el("buflist"), r = list.getBoundingClientRect(), was = list.scrollTop;
  const up = Math.max(0, r.top + EDGE_PX - moving.y);
  const down = Math.max(0, moving.y - r.bottom + EDGE_PX);
  /* not over the take-out box, which is under the list */
  if (moving.y <= r.bottom) list.scrollTop += (Math.min(down, EDGE_PX)
    - Math.min(up, EDGE_PX)) / 4;
  if (list.scrollTop !== was) aimDrag();
  moving.frame = requestAnimationFrame(scrollList);
}

/* the click that ends a drag opens nothing */
function swallowClick(){
  const swallow = (c) => { c.preventDefault(); c.stopPropagation(); };
  document.addEventListener("click", swallow, {capture: true, once: true});
  setTimeout(() => document.removeEventListener("click", swallow, true));
}
document.addEventListener("pointerup", (e) => {
  if (press?.id === e.pointerId) dropPress();
  if (dragId === e.pointerId){ dragId = null; swallowClick(); }
  if (moving?.id !== e.pointerId) return;
  const {drop, ready} = stopMoving();
  if (!drop || !ready) return;
  if (drop.problem) notice(drop.problem, "bad"); else doDrop(drop);
});
document.addEventListener("pointercancel", (e) => {
  if (press?.id === e.pointerId) dropPress();
  if (dragId === e.pointerId) dragId = null;
  if (moving?.id === e.pointerId) stopMoving();
});
/* once a row is held, the finger moves it and not the list */
navEl.addEventListener("touchmove", (e) => { if (moving) e.preventDefault(); },
  {passive: false});
navEl.addEventListener("contextmenu", (e) => {
  if (moving || press?.finger) e.preventDefault();
});

/* ---- by keyboard ---- */
const say = (text) => { el("movesay").textContent = text; };

/* "Move…": the arrows go through every place a drag could end, Enter drops there. The
   bar's buttons do the same without a keyboard */
function startMove(from, li){
  if (!li){ notice(goneWords([from.thread ?? from.key]), "bad"); return; }
  const places = placesFor(arrangement(), from);
  if (!places.length){ notice(`There is nowhere to move ${rowTitle(from)}.`); return; }
  const below = places.findIndex((p) => p.after);
  /* between the places above the row and those below it */
  const at = (below < 0 ? places.length : below) - .5;
  startMoving(from, li, {places, at}); moveBar.hidden = false;
  const r = li.getBoundingClientRect();
  showLabel(`Move ${rowTitle(from)}`, false, r.left + 24, r.bottom + 4);
  say(`Moving ${rowTitle(from)}. Up and down arrows choose a place, Enter drops it `
    + "there, Escape cancels.");
}
function stepMove(by){
  const {places, at} = moving, to = by > 0 ? Math.floor(at) + 1 : Math.ceil(at) - 1;
  moving.at = Math.max(0, Math.min(to, places.length - 1));
  const drop = moving.drop = places[moving.at], node = markOf(drop);
  lightMark(drop, true); node.scrollIntoView({block: "nearest"});
  const r = node.getBoundingClientRect();
  showLabel(drop.words, false, r.left + 24, r.bottom + 4); say(drop.words);
}
/* a keyboard move ends where it began: on the moved row's ⋯ */
const focusRow = ({thread, squad}) =>
  (squad ? headOf[squad] : rowOf[thread])?.querySelector(".more").focus();
async function endMove(){
  if (!moving.drop){ say("Choose a place first."); return; }
  const {drop, from} = stopMoving();
  say(""); await doDrop(drop); focusRow(from);
}
function cancelMove(){ const {from} = stopMoving(); say("Not moved."); focusRow(from); }
const MOVE_KEYS = {ArrowUp: () => stepMove(-1), ArrowDown: () => stepMove(1),
  Enter: endMove, Escape: cancelMove, Tab: cancelMove};
/* first of all: Escape would close the drawer too, and Enter press the row's button */
document.addEventListener("keydown", (e) => {
  if (!moving || !(moving.places ? MOVE_KEYS[e.key] : e.key === "Escape")) return;
  if (e.key !== "Tab") e.preventDefault();
  e.stopPropagation();
  if (e.key === "Escape") cancelMove();
  else if (!(e.repeat && e.key === "Enter")) MOVE_KEYS[e.key]();
}, true);
document.addEventListener("pointerdown", (e) => {
  if (moving?.places && !e.target.closest("#movebar")) cancelMove();
}, true);
[["move-up", MOVE_KEYS.ArrowUp], ["move-down", MOVE_KEYS.ArrowDown],
  ["move-drop", endMove], ["move-cancel", cancelMove]]
  .forEach(([id, act]) => { el(id).onclick = act; });
