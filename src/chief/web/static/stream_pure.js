
/* within a few lines of the bottom counts as "following the output" */
function nearBottom(box){
  return box.scrollHeight - box.scrollTop - box.clientHeight < 48;
}

/* text with the whitespace that streaming and storage disagree on removed */
const squash = (text) => text.replace(/\s+/g, "");

/* a group chat block's text without its tags, each a line of its own (group_text.py) */
const groupText = (block) => block.replace(/^<group_chat[^\n]*\n/, "")
  .replace(/\n<\/group_chat\w*>$/, "");

/* what a bubble holds at its final: what streamed, unless the final extends it —
   a reply joined mid-stream (chat switch, SSE reconnect) holds only its tail.
   With tool frames off one bubble spans several model calls; the final is then
   only the last call, so the streamed text is kept. A final sharing nothing with
   what streamed (an error that cut the reply off) is null: a row of its own. */
function finalText(streamed, final){
  const s = squash(streamed), f = squash(final);
  if (f.endsWith(s)) return final;
  return s.includes(f) ? streamed : null;
}

/* client-only rows still placeable: after more of the owner's messages than
   are stored means the transcript shrank (/clear, compaction), and they belonged
   to what it lost */
const liveEphemeral = (list, owners) => list.filter((e) => e.after <= owners);

/* whether the rows on screen say what is stored. Tool and thinking rows don't
   count (a stream policy may hide them), nor how chief's text splits into rows
   between two owner messages. A shortened line counts by its summary. */
function sameTranscript(shown, stored){
  const flat = (rows) => {
    const out = [""];
    rows.forEach((r) => {
      if (r.role === "owner") out.push(squash(r.text), "");
      else if (r.role === "shortened") out.push(squash(r.summary), "");
      else if (r.role === "chief") out[out.length - 1] += squash(r.text);
    });
    return out.join("\n");
  };
  return flat(shown) === flat(stored);
}

/* the id a history opens its shortened line with: the rows above it load from there */
const cursorOf = (rows) => rows.find((r) => r.role === "shortened")?.id ?? null;

/* frames held back while history loaded -> index of the first one that history
   does not already show. Storage is in order, so everything before a stored
   frame is stored too. `shown` is how many of the owner's messages were on screen:
   no more can be new than history has beyond them, however alike their text. */
function firstUnstored(frames, rows, shown){
  let fresh = rows.filter((r) => r.role === "owner").length - shown;
  const last = (role) => rows.filter((r) => r.role === role).at(-1)?.text;
  const owner = last("owner"), chief = last("chief");
  /* a tool step, or a text the owner got, that history has under its call id */
  const calls = new Set(rows.filter((r) => r.call_id).map((r) => r.call_id));
  const isNew = new Set(frames.filter((f) => f.type === "inbound" && fresh-- > 0));
  return 1 + frames.findLastIndex((f) =>
    (isNew.has(f) && owner != null && squash(f.text) === squash(owner)) ||
    (f.type === "final" && chief != null && squash(f.text) === squash(chief)) ||
    ((f.type === "tool" || f.type === "text") && !!f.call_id && calls.has(f.call_id)));
}
