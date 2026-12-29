/* The squad page's DOM-free helpers: which "#N" in a text is a task reference,
   which fields a task edit changes, and whom an "@" offers, marks and wakes. Tests run
   them under node. */

/* Splits a text into plain strings and what `pick` makes of each match of a pattern;
   a match it makes nothing of stays plain. */
function splitText(text, pattern, pick) {
  const pieces = [];
  let last = 0;
  for (const m of text.matchAll(pattern)) {
    const piece = pick(m);
    if (!piece) continue;
    if (m.index > last) pieces.push(text.slice(last, m.index));
    pieces.push({ ...piece, text: m[0] });
    last = m.index + m[0].length;
  }
  if (last < text.length) pieces.push(text.slice(last));
  return pieces;
}

/* Splits a post or task text into plain strings and {number, text} task
   references. "#N" links only when task N exists, and not when it is glued to
   a word or an entity (a#12, &#12;, #12abc, #012). */
function taskRefs(text, numbers) {
  const known = new Set(numbers);
  return splitText(text, /(?<![\w&])#([1-9]\d*)(?!\w)/g, (m) =>
    known.has(Number(m[1])) && { number: Number(m[1]) });
}

/* The task fields that differ between two versions of a task: only those keys
   come back, with the new value. Lists are compared as sets, so a reorder is
   no change. */
function taskChange(before, after) {
  const sameItems = (a, b) =>
    JSON.stringify([...new Set(a)].sort()) === JSON.stringify([...new Set(b)].sort());
  const changed = {};
  for (const key of ["name", "description", "status", "note", "depends_on", "assignees"]) {
    const same = Array.isArray(before[key])
      ? sameItems(before[key], after[key])
      : before[key] === after[key];
    if (!same) changed[key] = after[key];
  }
  return changed;
}

/* The rules for "@" below are the server's (squads/mentions.py), for the page to say
   beforehand what a post will do. An "@" glued to a word, as in an address, starts no
   name, and one in code names nobody. */
const LETTER = "\\p{L}\\p{N}_";
const MENTION_START = `(?<![${LETTER}./+-])@`;
const POST_CODE = /```[\s\S]*?(?:```|$)|`[^`\n]*`/g;
const POST_OWNER = "the owner";  /* the author the server gives the owner's posts */

/* Splits a text into plain strings and its mentions: {threads, text} for a name, with
   the threads it wakes, or {stray, text} for an "@" that names no one. */
function mentionRefs(text, members) {
  const everyone = members.map((m) => m.thread);
  const names = new Map(members.flatMap((m) =>
    [[m.thread, [m.thread]], [m.name, [m.thread]]]));
  names.set("everyone", everyone).set("all", everyone).set("owner", []);
  const known = [...names.keys()].sort((a, b) => b.length - a.length)
    .map((name) => name.replace(/[\\^$.*+?()[\]{}|/]/g, "\\$&")).join("|");
  const ends = `(?![${LETTER}-]|[.:/][${LETTER}])`;
  const other = `[${LETTER}][${LETTER}.:/-]*`;
  const mention = new RegExp(`${MENTION_START}(?:(${known})${ends}|(${other}))`, "gu");
  return splitText(text, mention, (m) =>
    m[1] ? { threads: names.get(m[1]) } : { stray: m[2].replace(/[.:/-]+$/, "") });
}

/* The members a post wakes: whom it names but its author, or the leader when the
   owner names no one. `stray` is its first "@" that names no one, which the server
   refuses. */
function wakesOf(text, author, members) {
  const refs = mentionRefs(text.replace(POST_CODE, " "), members);
  const named = new Set(refs.flatMap((r) => r.threads ?? []));
  const woken = members.filter((m) => named.has(m.thread) && m.name !== author);
  const leads = author === POST_OWNER && !woken.length;
  return { woken: leads ? members.filter((m) => m.role === "leader") : woken,
    stray: refs.find((r) => r.stray)?.stray };
}

const nameList = (names) => new Intl.ListFormat("en").format(names);

/* What the message box says a message of the owner's will do once posted. */
function wakeHint(text, members) {
  const { woken, stray } = wakesOf(text, POST_OWNER, members);
  if (stray) return `@${stray} is not in this squad, so this can\u2019t be posted.`;
  const names = woken.map((m) =>
    m.role === "leader" ? `${m.name} (the leader)` : m.name);
  return `This will wake ${nameList(names)}.`;
}

/* The names to offer for the "@" word that ends `text`, which is the message up to
   the caret: {at, typed, names}, `at` being where its "@" is. Null when it ends in
   none. A name may hold spaces. The server wakes nobody for "@owner", and "@all" is
   "@everyone", so a session called either can't be named that way. */
function mentionOffers(text, members) {
  const at = [...text.matchAll(new RegExp(MENTION_START, "gu"))].at(-1)?.index;
  if (at === undefined) return null;
  const typed = text.slice(at + 1);
  const own = members.map((m) => m.name).filter((n) => !["owner", "all"].includes(n));
  const names = [...new Set([...own, "everyone"])];
  const start = typed.toLowerCase();
  return { at, typed, names: names.filter((n) => n.toLowerCase().startsWith(start)) };
}

/* Which post each woken session still owes an answer to, as a map of thread to post
   id: the newest that woke it, until it posts, or ends a turn without posting. `ended`
   gives each thread the newest post there was when its last turn ended. */
function owedAnswers(posts, members, ended) {
  const owed = new Map();
  for (const p of posts) {
    for (const m of wakesOf(p.text, p.author, members).woken) owed.set(m.thread, p.id);
    for (const m of members)
      if (m.name === p.author || ended[m.thread] === p.id) owed.delete(m.thread);
  }
  return owed;
}
