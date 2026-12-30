
/* the squad a session leads or belongs to, or undefined */
const squadOf = (squads, tk) =>
  squads.find((g) => g.leader === tk || g.members.includes(tk));

/* the sidebar's order, top down: pinned chats lead, and each group keeps the
   order it came in. state.sessions stays newest first, so unpinning is exact.
   A squad is one unit: its leader, then its members in join order, placed where
   its newest session sits. Only a pinned leader lifts it; a member's pin is idle */
const sidebarOrder = (sessions, squads = []) => {
  const byThread = new Map(sessions.map((s) => [s.thread, s]));
  const units = [], placed = new Set();
  for (const s of sessions){
    const squad = squadOf(squads, s.thread);
    if (!squad){ units.push({pinned: !!s.pinned, rows: [s]}); continue; }
    if (placed.has(squad)) continue;
    placed.add(squad);
    const rows = [squad.leader, ...squad.members]
      .map((tk) => byThread.get(tk)).filter(Boolean);
    units.push({pinned: !!byThread.get(squad.leader)?.pinned, rows});
  }
  return units.sort((a, b) => b.pinned - a.pinned).flatMap((u) => u.rows);
};

/* the request a drop makes, or null when nothing changes. `to` is {out: true} for
   the take-out zone, else {thread} for a row, or {squad} for a squad's header.
   A leader leaving a squad that has members needs a choice: {leaderLeaves}. */
function squadMove(squads, from, to){
  const home = squadOf(squads, from);
  if (to.out){
    if (!home) return null;
    if (home.leader === from) return {leaderLeaves: home};
    return {path: "remove", body: {squad: home.name, session: from}};
  }
  if (to.thread === from) return null;
  const into = to.squad ?? squadOf(squads, to.thread)?.name;
  if (into === undefined){
    return {path: "create", body: {leader: to.thread, member: from}};
  }
  if (home?.name === into) return null;
  return {path: "add", body: {squad: into, session: from}};
}

/* most urgent first */
const STATUS_LABELS = {needs_you: "Needs you", error: "Error", working: "Working",
  stopped: "Stopped", waiting: "Waiting", idle: "Idle"};
/* the words for a status; "" for a chat the server has given none, such as a draft */
const statusWords = (st) => st ? STATUS_LABELS[st.status] : "";
/* the same with the reason why, its chats named; an error's own text already starts
   by saying so */
const statusLine = (st) => [statusWords(st), st && shownAs(st.reason.replace(/^error: /i, ""))]
  .filter(Boolean).join(": ");
/* the chats that are not idle, most urgent first, and in the order given within a
   status: a folded squad has room for a few of these, and counts the rest */
const byUrgency = (threads, statuses) => {
  const ranks = Object.keys(STATUS_LABELS);
  const rank = (tk) => ranks.indexOf(statuses[tk]?.status ?? "idle");
  return threads.filter((tk) => rank(tk) !== ranks.indexOf("idle"))
    .sort((a, b) => rank(a) - rank(b));
};
/* the letter an icon shows: the name's first character, whole even for an emoji */
const initialOf = (name) => [...(name || "")][0] ?? "?";

/* mirrors the server: any chat but Main, once it is not guarded */
const deletable = (s) => s.thread !== "web:main" && !s.shielded;

const GROUP_RE = /^[0-9a-f]{32}$/i;
const DRAFT = "web:(new chat)";  /* an unsent chat; named by its first message */
/* the labels the server gave iMessage chats (a `name` on a /sessions row), by thread */
const chatNames = new Map();

/* takes the labels of a /sessions reply and says whether one changed: a row without
   a name loses its label, and a chat the reply does not list keeps it */
function learnNames(rows){
  let changed = false;
  for (const r of rows){
    if (r.name !== undefined){
      if (chatNames.get(r.thread) !== r.name) changed = true;
      chatNames.set(r.thread, r.name);
    } else if (chatNames.delete(r.thread)) changed = true;
  }
  return changed;
}

/* the chats a reply does not store yet: a new chat keeps its place until its first turn */
const unsavedChats = (sessions, rows) =>
  sessions.filter((s) => s.count == null && !rows.some((x) => x.thread === s.thread));

function threadTitle(tk){
  if (tk === "web:main") return "Main";
  if (tk === DRAFT) return "New chat";
  if (chatNames.has(tk)) return chatNames.get(tk);
  if (GROUP_RE.test(tk)) return "Group " + tk.slice(0, 4);
  return tk.startsWith("web:") ? tk.slice(4) : tk;
}

/* a server text that may name a chat: a bare key, or a key after the lead the server
   puts before it. The key shows as its chat's label, and the lead stays as written */
const LEADS = /^(for your answer in |the leader |member )?(.*)$/s;
const shownAs = (text) =>
  text.replace(LEADS, (_, lead = "", key) => lead + (chatNames.get(key) ?? key));

/* a new chat's thread key, from its first message; `taken` are existing keys.
   The server percent-encodes the key into a folder name (at most 255 bytes), so
   the cut counts encoded bytes, and whole characters: never half an emoji. It also
   collapses whitespace in a key (tidy_key), so SPACES holds all that Python's does.
   It refuses some names (clean_name, squads/text.py), so none is made here: nameable
   leaves out a leading "-", ":", '"' and what does not print, and a message that is
   only one of KEPT_NAMES names a plain "Chat". */
const NAME_CHARS = 40, NAME_BYTES = 150, SPACES = /[\s\x1c-\x1f\x85:]+/g;
const KEPT_NAMES = ["owner", "the owner", "everyone", "all", "you"];
const nameable = (text) => text.toWellFormed().replace(SPACES, " ")
  .replace(/["\p{C}]/gu, "").replace(/ +/g, " ").replace(/^[ -]+/, "").trimEnd();
function cutName(line){
  let name = "", chars = 0, bytes = 0;
  for (const c of line){
    chars++; bytes += /[a-z0-9]/.test(c) ? 1 : 3 * new Blob([c]).size;
    if (chars > NAME_CHARS || bytes > NAME_BYTES) return name.replace(/\s+\S*$/, "");
    name += c;
  }
  return name;
}
function chatKey(text, taken){
  const cut = cutName(text.startsWith("/") ? "" : nameable(text));
  const line = cut.replace(/[\s.,;!?]+$/, "");
  const name = line && !KEPT_NAMES.includes(line.toLowerCase()) ? line : "Chat";
  const used = new Set(taken.map((t) => t.toLowerCase()));
  let key = "web:" + name;
  for (let n = 2; used.has(key.toLowerCase()); n++) key = `web:${name} ${n}`;
  return key;
}

/* the server's times are UTC, with or without an offset */
function ago(iso, now){
  if (!iso) return "";
  const at = Date.parse(/(Z|[+-]\d\d:\d\d)$/.test(iso) ? iso : iso + "Z");
  const min = Math.floor((now - at) / 60000);
  if (min < 1) return "now";
  if (min < 60) return min + "m";
  if (min < 1440) return Math.floor(min / 60) + "h";
  return Math.floor(min / 1440) + "d";
}

/* the same, for a time in epoch seconds, as the squad page's posts and finished sessions give it */
function agoAt(seconds, now){ return ago(new Date(seconds * 1000).toISOString(), now); }
