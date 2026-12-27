
/* within a few lines of the bottom counts as "following the output" */
function nearBottom(box){
  return box.scrollHeight - box.scrollTop - box.clientHeight < 48;
}

/* text with the whitespace that streaming and storage disagree on removed */
const squash = (text) => text.replace(/\s+/g, "");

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

/* client-only rows still placeable: anchored past the stored rows means the
   transcript shrank (/clear, compaction), and they belonged to what it lost */
const liveEphemeral = (list, stored) => list.filter((e) => e.anchor <= stored);

/* whether the rows on screen say what is stored. Tool and thinking rows don't
   count (a stream policy may hide them), nor how chief's text splits into rows
   between two owner messages. */
function sameTranscript(shown, stored){
  const flat = (rows) => {
    const out = [""];
    rows.forEach((r) => {
      if (r.role === "owner") out.push(squash(r.text), "");
      else if (r.role === "chief") out[out.length - 1] += squash(r.text);
    });
    return out.join("\n");
  };
  return flat(shown) === flat(stored);
}

/* frames held back while history loaded -> index of the first one that history
   does not already show. Storage is in order, so everything before a stored
   frame is stored too. */
function firstUnstored(frames, rows){
  const last = (role) => rows.filter((r) => r.role === role).at(-1)?.text;
  const owner = last("owner"), chief = last("chief");
  const calls = new Set(rows.filter((r) => r.role === "tool").map((r) => r.call_id));
  return 1 + frames.findLastIndex((f) =>
    (f.type === "inbound" && owner != null && squash(f.text) === squash(owner)) ||
    (f.type === "final" && chief != null && squash(f.text) === squash(chief)) ||
    (f.type === "tool" && !!f.call_id && calls.has(f.call_id)));
}
