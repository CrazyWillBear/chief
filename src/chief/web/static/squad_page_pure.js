/* The squad page's DOM-free helpers: which "#N" in a text is a task reference,
   which fields a task edit changes, and which names an "@" offers. Tests run them
   under node. */

/* Splits a post or task text into plain strings and {number, text} task
   references. "#N" links only when task N exists, and not when it is glued to
   a word or an entity (a#12, &#12;, #12abc, #012). */
function taskRefs(text, numbers) {
  const known = new Set(numbers);
  const pieces = [];
  let last = 0;
  for (const m of text.matchAll(/(?<![\w&])#([1-9]\d*)(?!\w)/g)) {
    if (!known.has(Number(m[1]))) continue;
    if (m.index > last) pieces.push(text.slice(last, m.index));
    pieces.push({ number: Number(m[1]), text: m[0] });
    last = m.index + m[0].length;
  }
  if (last < text.length) pieces.push(text.slice(last));
  return pieces;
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

/* An "@" that can start a name, by the server's rule (squads/mentions.py): not one
   glued to a word, as in an address. */
const MENTION_START = "(?<![\\p{L}\\p{N}_./+-])@";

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
