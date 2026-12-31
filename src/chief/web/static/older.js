
/* The folded rows above the transcript: older messages that a shortening left out
   of what chief works from. They load a step at a time as the page scrolls up,
   into a box above the log, and sit above the line that closes them. */
const olderBox = el("older");
const TOP_MARGIN = 200;  /* px from the top at which the next step loads */
let older = {tk: null, line: null, before: null, busy: false};

/* rows made by the page's own add functions, into a fragment: they land there,
   not at the end of the log */
function rowsInto(rows){
  const box = document.createDocumentFragment();
  rowBox = box;
  try { rows.forEach(addRow); } finally { rowBox = log; }
  return box;
}

/* the line that closes folded rows: it opens to the short version chief works from */
function addLine(r){
  const d = details("shortened", r.text);
  d.raw = r.summary;
  setMarkdown(d.appendChild(make("div", "body md")), r.summary);
  rowBox.appendChild(d); return d;
}

/* the folded rows above `line` (the id of the line that closes them, or null) */
function resetOlder(tk, line){
  older = {tk, line, before: line, busy: false};
  olderBox.replaceChildren();
}
/* what is loaded stays while it sits above the same line; a new line starts over */
function keepOlder(tk, line){
  if (older.tk !== tk || older.line !== line) resetOlder(tk, line);
}

/* one step further up; false when none is left, or the page moved on meanwhile */
async function loadOlder(){
  const state = older;
  if (state.busy || state.before == null) return false;
  state.busy = true;
  const data = await getJSON("/history/older?thread=" + encodeURIComponent(state.tk) +
    "&before=" + state.before);
  state.busy = false;
  if (!data || state !== older) return false;
  const fromBottom = scroller.scrollHeight - scroller.scrollTop;
  olderBox.prepend(rowsInto(data.rows));
  state.before = data.before;
  /* the view keeps showing what it showed, whatever the step added above it */
  scroller.scrollTop = scroller.scrollHeight - fromBottom;
  return state.before != null;
}

/* steps while the page is short, or scrolled up to where the next one is due */
async function fillOlder(){
  while (scroller.clientHeight && scroller.scrollTop < TOP_MARGIN) {
    if (!await loadOlder()) return;
  }
}
