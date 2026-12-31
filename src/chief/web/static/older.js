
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
/* what is loaded stays while it sits above the same line. A shortening while the page
   is open moves the line up: `gap` (from foldedSince) goes in below what is loaded,
   and the older rows still load from where they did. Anything else starts over */
function keepOlder(tk, line, gap){
  if (older.tk === tk && older.line === line) return;
  if (gap && older.tk === tk){ older.line = line; olderBox.append(rowsInto(gap)); }
  else resetOlder(tk, line);
}

const olderUrl = (tk, before, since) => "/history/older?thread=" + encodeURIComponent(tk) +
  "&before=" + before + (since == null ? "" : "&since=" + since);

/* the folded rows from the line on screen up to `line`, which a shortening just made.
   They were on screen, so they stay above the page. Null when none is needed or they
   don't join what is on screen; false when a fetch failed, so the page keeps as it is */
async function foldedSince(tk, line){
  const since = older.line;
  if (older.tk !== tk || line == null || line === since) return null;
  let rows = [], before = line;
  while (before != null && (since == null || before > since)){
    const data = await getJSON(olderUrl(tk, before, since));
    if (!data) return false;
    rows = [...data.rows, ...rows];
    before = data.before;
  }
  return since == null || before === since ? rows : null;
}

/* the messages in the view, by place: a message's index keeps its place when rows
   are added above it. Lines are not messages, so they don't count */
const MSGS = "#older .msg, #log .msg:not(.eph)";
function viewAnchor(){
  const top = scroller.getBoundingClientRect().top;
  const msgs = [...scroller.querySelectorAll(MSGS)];
  const index = msgs.findIndex((m) => m.getBoundingClientRect().bottom > top);
  return index < 0 ? null : {index, top: msgs[index].getBoundingClientRect().top};
}
function moveTo(anchor){
  const msg = scroller.querySelectorAll(MSGS)[anchor.index];
  if (msg) scroller.scrollTop += msg.getBoundingClientRect().top - anchor.top;
}

/* one step further up; false when none is left, or the page moved on meanwhile */
async function loadOlder(){
  const state = older;
  if (state.busy || state.before == null) return false;
  state.busy = true;
  const data = await getJSON(olderUrl(state.tk, state.before));
  state.busy = false;
  if (state !== older) return false;
  if (!data){
    /* at the top nothing scrolls, so no scroll event would ask again: offer a retry */
    if (!olderBox.querySelector(".retry")){
      const retry = make("button", "link retry", "Couldn\u2019t load older messages. Try again");
      retry.type = "button"; retry.onclick = fillOlder;
      olderBox.prepend(retry);
    }
    return false;
  }
  const fromBottom = scroller.scrollHeight - scroller.scrollTop;
  olderBox.querySelector(".retry")?.remove();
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
