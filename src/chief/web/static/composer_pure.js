/* What the message box and the line above it say: a chat's model, effort and room, and
   its subagents. Run under node with permission_groups_pure.js
   and runs_pure.js. */

const SOON = 10;  /* percent of room left from which a shortening is near */

/* how far a chat is from being shortened, as the percent of room left; null if unknown */
function roomLeft(room){
  if (!room) return null;
  if (!(room.used < room.limit)) return 0;  /* only a reached limit shows none left */
  return Math.max(1, Math.min(100, 100 - Math.round(100 * room.used / room.limit)));
}
const roomWords = (left) => left === null ? "Room not known yet"
  : `${left}% room left${left <= SOON ? ", shortens soon" : ""}`;

/* the parts of a chat's context, in the bar's order, so a colour always means one part */
const ROOM_PARTS = [["prompt", "Chief\u2019s own prompt"], ["files", "Soul and Instructions"],
  ["notes", "Skills and package notes"], ["tools", "Tool descriptions"],
  ["people", "Messages from people"], ["replies", "Chief\u2019s messages"],
  ["results", "Tool results"], ["summary", "Summary of earlier messages"]];

/* the server's estimate of each part, scaled so they add up to `used`; none for a part
   with nothing in it */
function roomParts(estimates, used){
  const parts = ROOM_PARTS.filter(([key]) => estimates?.[key] > 0);
  const total = parts.reduce((sum, [key]) => sum + estimates[key], 0);
  let run = 0, given = 0;
  return parts.map(([key, name]) => {
    run += estimates[key];
    const upTo = Math.round(used * run / total), tokens = upTo - given;
    given = upTo;
    return {key, name, tokens};
  });
}

const effortWords = ({effort_sent: sent, effort_now: level}) => !sent ? "no effort levels"
  : level === "off" ? "effort off" : `${level} effort`;

/* the model button's two lines, from a `composer` frame; `later` once a change was made
   that the reply being written does not have */
function modelLine(f, later){
  const name = f.running ?? f.model ?? f.default_model;
  /* whose settings these are; `oneOff` and the rest are runs_pure.js's */
  const who = oneOff(f) ? "This chat only"
    : profileLabel(f) + (changedValues(f).length ? ", changed here" : "");
  const line = later ? "From the next reply"
    : f.spent ? `Budget spent, ${f.running ? effortWords(f) : "no replies"}`
    : `${who}, ${effortWords(f)}`;
  return {name, line};
}

/* a subagent's status: its words, and which of the chat list's marks it has */
const RUN_STATES = {
  working: ["Working", "working"], queued: ["Waiting its turn", "waiting"],
  asked: ["Asked chief", "waiting"], needs_ok: ["Needs your OK", "needs_you"],
  finished: ["Finished", "done"], failed: ["Failed", "error"],
  timed_out: ["Ran out of time", "error"], cancelled: ["Cancelled", "stopped"],
  budget: ["Stopped by the budget", "stopped"], squad: ["Stopped by the squad", "stopped"]};
const DID_NOT_FINISH = ["failed", "timed_out", "budget", "squad"];

/* one sentence for a chat's runs: `head`, then `attention`, what the owner should see */
function runsSummary(runs){
  const count = (test) => runs.filter(test).length, n = runs.length;
  const ok = count((r) => r.status === "needs_ok");
  const bad = count((r) => DID_NOT_FINISH.includes(r.outcome));
  const on = count((r) => !r.outcome);
  const attention = [ok && `${ok} ${ok > 1 ? "need" : "needs"} your OK`,
    bad && `${bad} didn't finish`].filter(Boolean).join(", ");
  const tail = attention ? "" : on === n ? " working" : on ? `, ${on} still working`
    : runs.every((r) => r.outcome === "finished") ? " finished" : " stopped";
  return {head: `${n} subagent${n === 1 ? "" : "s"}${tail}`, attention};
}

const oneDecimal = (n) => String(Math.round(n * 10) / 10);
const shortTokens = (n) => n < 1000 ? String(n) : n < 10000 ? `${oneDecimal(n / 1000)}k`
  : n < 999500 ? `${Math.round(n / 1000)}k` : `${oneDecimal(n / 1e6)}M`;
/* the server's clock may run ahead of this one */
function spanOfTime(seconds){
  const s = Math.max(0, Math.floor(seconds));
  return s < 60 ? `${s} sec` : s < 3600 ? `${Math.floor(s / 60)} min`
    : `${Math.floor(s / 3600)} h ${Math.floor(s / 60) % 60} min`;
}
/* a row's second line; `now` in epoch seconds, as a run's times are */
const runMeta = (r, now) => r.status === "queued" && !r.tokens ? "Not started"
  : `${spanOfTime((r.ended ?? now) - r.started)}, ${shortTokens(r.tokens)} used`;
