
/* the squad a session leads or belongs to, or undefined */
const squadOf = (squads, tk) =>
  squads.find((g) => g.leader === tk || g.members.includes(tk));

/* the sidebar's units, top down, as the owner's saved `order` of keys ranks them, or,
   with nothing arranged, in the order the sessions came in (newest first).
   state.sessions stays newest first either way, so unpinning is exact. A squad is one
   unit, its leader and then its members, placed where its newest session sits. A unit
   the order lacks is new: it goes on top, the newest made first. A squad the order
   lacks takes its leader's place */
function rankedUnits(sessions, squads = [], order = []){
  const byThread = new Map(sessions.map((s) => [s.thread, s]));
  const units = [], placed = new Set();
  for (const s of sessions){
    const squad = squadOf(squads, s.thread);
    if (!squad){
      units.push({key: s.thread, lead: s.thread, pinned: !!s.pinned, rows: [s]});
      continue;
    }
    if (placed.has(squad)) continue;
    placed.add(squad);
    const rows = [squad.leader, ...squad.members]
      .map((tk) => byThread.get(tk)).filter(Boolean);
    units.push({key: squad.key, lead: squad.leader, squad, rows,
      pinned: !!byThread.get(squad.leader)?.pinned});
  }
  if (!order.length) return units;
  const places = new Map(order.map((key, i) => [key, i]));
  const placeOf = (u) => places.get(u.key) ?? places.get(u.lead) ?? -1;
  /* one not saved yet has no time: it is the newest there is */
  const made = (u) => byThread.get(u.lead)?.created ?? "~";
  return units.sort((a, b) => placeOf(a) - placeOf(b)
    || (placeOf(a) < 0 ? (made(b) > made(a)) - (made(b) < made(a)) : 0));
}
/* the same with pinned units leading. Only a pinned leader lifts a squad; a member's
   pin is idle */
const sidebarUnits = (sessions, squads, order) =>
  rankedUnits(sessions, squads, order).sort((a, b) => b.pinned - a.pinned);
const sidebarOrder = (sessions, squads, order) =>
  sidebarUnits(sessions, squads, order).flatMap((u) => u.rows);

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
