/* what dropping a sidebar row somewhere does. One answer serves the mouse, a finger
   and the keyboard. A `view` is {sessions, squads, order, mine, problems, folded,
   proxied, outside}: `mine` says My order is on screen, `problems` are the server's
   reasons a chat can't lead or join, `folded` holds the keys of folded squads,
   `proxied` the chats with a proxy and `outside` those with other people in them. A row is {thread} or a
   squad's header {squad: name}, with its `key` as the row dragged; {out: true} is the take-out box. */

const sameRow = (a, b) => a.thread === b.thread && a.squad === b.squad;
const isDraft = (unit) => !!unit.rows[0]?.draft;
/* the units as they show, and as the saved order ranks them; a draft has no place */
const shownUnits = (view) =>
  sidebarUnits(view.sessions, view.squads, view.mine ? view.order : [])
    .filter((u) => !isDraft(u));
const savedUnits = (view) =>
  rankedUnits(view.sessions, view.squads, view.order).filter((u) => !isDraft(u));
/* a unit's rows on screen, top down */
const unitRows = (view, unit) => !unit.squad ? [{thread: unit.key}]
  : [{squad: unit.squad.name}, ...(view.folded.includes(unit.key) ? []
    : unit.rows.map((s) => ({thread: s.thread})))];
/* the saved order's keys as the server stores them: a squad's, then its leader's */
const shownKeys = (view) =>
  savedUnits(view).flatMap((u) => u.squad ? [u.key, u.lead] : [u.key]);

/* how much of a row, at its top and at its bottom, is a line and not a box */
const LINE = .25;

/* what dropping `from` on the row `to` does, `at` that share of the way down it; null
   for nothing. The drop says what to send ({kind, ...}), what to light up (`mark`: a
   row, and the side of it a line is on), what to call it (`words`, which a screen
   reader hears, and `label`, when what is seen is shorter), what to warn of before it
   is made (`sub`), and, when the server would refuse it, its reason (`problem`). It may be sent much later, so a
   member's drop names its squad by key, to be looked up again then */
function dropOn(view, from, to, at){
  const units = shownUnits(view);
  const home = from.thread && squadOf(view.squads, from.thread);
  if (to.out) return home ? takeOut(view, home, from.thread, null, to) : null;
  const unit = units.find((u) => unitRows(view, u).some((r) => sameRow(r, to)));
  /* a squad by its key, which a rename keeps; a squad's chats have no unit of theirs */
  const own = units.find((u) => u.key === (from.squad ? from.key : from.thread));
  /* the row being dragged may be deleted while it is */
  const there = from.squad ? own : view.sessions.some((s) => s.thread === from.thread);
  if (!there || !unit || unit === own) return null;
  const rows = unitRows(view, unit), i = rows.findIndex((r) => sameRow(r, to));
  /* a squad is dropped by no box, so each half of a unit is a line */
  if (from.squad) return moveUnit(view, units, own, unit, (i + at) / rows.length >= .5);
  const line = (below) => home
    ? takeOut(view, home, from.thread, lineAt(view, units, null, unit, below))
    : moveUnit(view, units, own, unit, below);
  if (i === 0 && at < LINE) return line(false);
  if (unit.squad && unit.squad === home) return placeIn(home, from.thread, to, at);
  if (i === rows.length - 1 && at > 1 - LINE) return line(true);
  return unit.squad ? join(view, unit.squad, from.thread, to)
    : create(view, from.thread, to);
}

/* the line above or below a unit: what goes there goes before the unit with key
   `before` in the saved order. Below is right after the unit there, whatever shows
   under it: pinned and unpinned units share one order. `slot` tells one line on
   screen from another */
function lineAt(view, units, own, unit, below){
  const saved = savedUnits(view).filter((u) => u.key !== own?.key);
  const next = saved[saved.findIndex((u) => u.key === unit.key) + 1];
  const rows = unitRows(view, unit), at = units.indexOf(unit) + below;
  return {before: below ? next?.key ?? null : unit.key, pinned: unit.pinned,
    slot: `${at} ${unit.pinned}`, at,
    mark: {...rows[below ? rows.length - 1 : 0], side: below ? "bottom" : "top"},
    words: `${below ? "below" : "above"} ${unitTitle(unit)}`};
}
const unitTitle = (unit) => unit.squad ? unit.squad.name : threadTitle(unit.key);
const pinWords = (pinned) =>
  pinned === undefined ? "" : pinned ? " and pin" : " and unpin";

function moveUnit(view, units, own, unit, below){
  const {before, pinned, at, slot, mark, words} = lineAt(view, units, own, unit, below);
  const here = units.indexOf(own), crossed = pinned !== own.pinned;
  if (!crossed && (at === here || at === here + 1)) return null;  /* it is there */
  const drop = {kind: "move", key: own.key, before, slot, mark};
  if (crossed) drop.pinned = pinned;
  const move = !crossed ? "Move" : pinned ? "Pin and move" : "Unpin and move";
  drop.label = `${move} ${own.squad ? `squad ${own.squad.name} ` : ""}here`;
  if (!view.mine) drop.sub = "Switches to My order";
  return {...drop, words: `Move ${words}${pinWords(drop.pinned)}`};
}

function takeOut(view, squad, session, line, mark){
  const words = `Take out of ${squad.name}`;
  const drop = {kind: "out", squad: squad.key, session,
    mark: line ? line.mark : mark, label: words, words};
  if (squad.leader !== session && squad.members.length === 1)
    drop.sub = "Last member: this deletes the squad (asks first)";
  /* in Latest message it only leaves: no place and no pin to promise */
  if (!line || !view.mine) return drop;
  drop.line = {before: line.before}; drop.slot = line.slot;
  /* its own pin was idle in the squad, and counts again outside it */
  const pinned = !!view.sessions.find((s) => s.thread === session)?.pinned;
  if (pinned !== line.pinned) drop.line.pinned = line.pinned;
  drop.words += `, ${line.words}${pinWords(drop.line.pinned)}`;
  return drop;
}

/* a member's line among the others of its squad; the leader stays first */
function placeIn(squad, session, to, at){
  if (to.thread === session) return null;
  const refused = (problem) =>
    ({kind: "place", problem, mark: {...to, side: "box"}});
  if (squad.leader === session)
    return refused("The leader stays first. Drag the squad's name to move the squad");
  if (to.thread === squad.leader && at < .5) return refused("The leader stays first");
  const others = squad.members.filter((tk) => tk !== session);
  const on = squad.members.indexOf(to.thread);
  /* the header, and the leader's lower half: the line under the leader */
  const slot = on < 0 ? 0 : on + (at >= .5), was = squad.members.indexOf(session);
  if (!others.length || slot === was || slot === was + 1) return null;
  const before = squad.members[slot] ?? null;
  return {kind: "place", squad: squad.key, session, before,
    label: "Move here", sub: `in ${squad.name}`,
    mark: before ? {thread: before, side: "top"}
      : {thread: squad.members.at(-1), side: "bottom"},
    words: before ? `Place above ${threadTitle(before)} in ${squad.name}`
      : `Place last in ${squad.name}`};
}

/* a chat joins: last on the squad's name, first on its leader, else after a member */
function join(view, squad, session, to){
  const after = squad.members.indexOf(to.thread);
  const before = to.squad ? null : squad.members[after + 1] ?? null;
  const place = before === null ? "last" : after < 0 ? "first"
    : `after ${threadTitle(to.thread)}`;
  const role = squad.members_talk ? "join" : "join_closed";
  const learns = view.outside.includes(session) && squad.instructions
    && `People in this chat could learn ${squad.name}'s instructions`;
  return refusable({kind: "add", squad: squad.name, session, before,
    mark: {...to, side: "box"}, label: `Add to ${squad.name}`,
    words: `Add to ${squad.name}, ${place}`,
    sub: warnings(learns, losesProxy(view, session))},
  whyNot(view, session, role));
}

function create(view, member, to){
  const leader = threadTitle(to.thread);
  return refusable({kind: "create", leader: to.thread, member,
    mark: {...to, side: "box"}, words: `Make a squad with ${leader}`,
    sub: warnings(`${leader} leads it`, losesProxy(view, member))},
  whyNot(view, to.thread, "lead") ?? whyNot(view, member, "join"));
}
const losesProxy = (view, tk) =>
  view.proxied.includes(tk) && `${threadTitle(tk)} loses its proxy`;
const warnings = (...said) => said.filter(Boolean).join(". ");
/* the server's reason, naming the chat as its row does where it starts with its key */
function whyNot(view, tk, role){
  const why = view.problems[tk]?.[role];
  return why?.startsWith(tk) ? threadTitle(tk) + why.slice(tk.length) : why;
}
const refusable = (drop, problem) => problem ? {...drop, problem} : drop;

/* every place `from` may go, each once, top down, then the take-out box. `after` says
   whether a place is below the row that moves */
function placesFor(view, from){
  const found = new Map();
  const add = (drop, after) => {
    if (!drop || drop.problem) return;
    const {kind, squad, slot, before, leader} = drop;
    const id = JSON.stringify([kind, squad, slot ?? before ?? leader]);
    if (!found.has(id)) found.set(id, {...drop, after});
  };
  let after = false;
  for (const row of shownUnits(view).flatMap((u) => unitRows(view, u))){
    for (const at of [0, .5, 1]) add(dropOn(view, from, row, at), after);
    after ||= sameRow(row, from);
  }
  add(dropOn(view, from, {out: true}, 0), true);
  return [...found.values()];
}
