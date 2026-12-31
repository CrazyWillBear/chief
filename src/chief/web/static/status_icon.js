/* each chat's round icon: its first letter or its channel's mark, in a ring that shows
   what the chat is doing. The CSS draws the ring from data-status */
const BUBBLE_ICON = svgIcon('<path d="M4 4h12v9H9l-4 3.5V13H4z"/>');
const TERMINAL_ICON = svgIcon('<path d="M4 6l4 4-4 4M10 14h6"/>');
const RING = '<svg class="ring" viewBox="0 0 28 28"><circle class="track" cx="14" ' +
  'cy="14" r="12"/><circle class="arc" cx="14" cy="14" r="12"/></svg>';
/* the statuses a ring alone would not tell apart also get a badge on its corner */
const badgeIcon = (shapes) => `<svg viewBox="0 0 16 16">${shapes}</svg>`;
const BADGES = {
  needs_you: badgeIcon('<path d="M2.5 1.5h11A1.5 1.5 0 0 1 15 3v7a1.5 1.5 0 0 1-1.5 ' +
    '1.5H8l-3.5 3.2v-3.2h-2A1.5 1.5 0 0 1 1 10V3a1.5 1.5 0 0 1 1.5-1.5z"/>' +
    '<path class="cut" d="M6.2 5a1.85 1.85 0 1 1 2.6 1.7c-.6.25-.8.5-.8 1' +
    'M8 9.6v.05"/>'),
  error: badgeIcon('<path d="M8 1.8 15 14H1z"/>' +
    '<path class="cut" d="M8 6v3.6M8 11.9v.05"/>'),
  stopped: badgeIcon('<rect x="3" y="2.5" width="3.6" height="11" rx="1"/>' +
    '<rect x="9.4" y="2.5" width="3.6" height="11" rx="1"/>')};

/* each chat's status and reason: the server's for every row, then each frame's. A
   working chat is shown a second after its frame, so a short turn never flashes it */
const statusOf = {}, workingTimers = {};
function stopTimer(thread){
  clearTimeout(workingTimers[thread]); delete workingTimers[thread];
}
function setStatus(thread, st){
  rowChanges++;  /* a /sessions answer already in flight may predate this */
  stopTimer(thread);
  const show = () => { stopTimer(thread); statusOf[thread] = st; renderBuffers(); };
  if (st.status === "working") workingTimers[thread] = setTimeout(show, 1000);
  else show();
}
/* the statuses a /sessions answer gives; a chat whose Working is held back stays so */
function readStatuses(rows){
  for (const {thread, status, reason} of rows){
    if (status === "working" && thread in workingTimers) continue;
    stopTimer(thread); statusOf[thread] = {status, reason};
  }
}
function forgetStatus(thread){ stopTimer(thread); delete statusOf[thread]; }

function makeIcon(tag = "span"){
  const icon = make(tag, "icon"), face = span("face"), badge = span("badge");
  icon.innerHTML = RING;
  for (const drawn of [face, icon.firstChild, badge])
    drawn.setAttribute("aria-hidden", "true");  /* .sr says it in words */
  icon.prepend(face); icon.append(badge, span("sr")); return icon;
}
function paintIcon(icon, {thread, channel}){
  const [face, , badge, sr] = icon.children, st = statusOf[thread];
  if (channel === "web") face.textContent = initialOf(threadTitle(thread));
  else if (!face.firstChild)
    face.innerHTML = channel === "cli" ? TERMINAL_ICON : BUBBLE_ICON;
  const status = st?.status ?? "idle";
  if (icon.dataset.status !== status) badge.innerHTML = BADGES[status] || "";
  icon.dataset.status = status;
  icon.dataset.words = sr.textContent = statusLine(st);
}

/* a folded squad's chats that are not idle: an icon for the first few, which says its
   chat's name and opens it, and a count of the rest */
const STACK_MAX = 3;
function stackIcon(thread){
  const icon = makeIcon("button"); icon.type = "button"; icon.dataset.thread = thread;
  icon.onclick = () => switchTo(thread); return icon;
}
function paintStack(icons, rest, threads){
  const drawn = new Map([...icons.children].map((i) => [i.dataset.thread, i]));
  placeRows(icons, threads.slice(0, STACK_MAX).map((tk) => {
    const icon = drawn.get(tk) || stackIcon(tk);
    paintIcon(icon, sessionOf(tk) || {thread: tk, channel: "web"});
    icon.dataset.words = icon.lastChild.textContent =
      `${threadTitle(tk)}: ${icon.dataset.words}`;
    return icon;
  }));
  const more = threads.length - icons.children.length;
  icons.hidden = !threads.length; rest.hidden = !more;
  rest.replaceChildren(`+${more}`, span("sr", " more not idle"));
}

/* the words of the icon or check mark under the mouse, or of the icon or header mark the
   keyboard is on: shown at once, where a title waits. A touch screen has them in the row's menu */
let tipFor = null;
function showTip(){
  const tip = el("tip"), words = tipFor?.isConnected ? tipFor.dataset.words : "";
  if (!words){ tip.hidePopover(); return; }
  tip.textContent = words; tip.showPopover();
  const r = tipFor.getBoundingClientRect();
  placePopover(tip, r.left, r.bottom + 6);
}
function tipOn(icon){ if (tipFor !== icon){ tipFor = icon; showTip(); } }
document.addEventListener("pointerover", (e) => {
  const icon = e.pointerType !== "touch" && e.target.closest?.("[data-words]");
  if (icon) tipOn(icon);
});
document.addEventListener("pointerout", (e) => {
  const icon = e.target.closest?.("[data-words]");
  if (icon && !icon.contains(e.relatedTarget)) tipOn(null);
});
document.addEventListener("focusin", (e) => {
  if (e.target.matches(".cp-minus:focus-visible")) return tipOn(e.target.closest("[data-words]"));
  if (!e.target.matches("#rank:focus-visible, #buflist :is(.open,.icon):focus-visible")) return;
  tipOn(e.target.matches(".icon, #rank") ? e.target : e.target.querySelector(".icon"));
});
document.addEventListener("focusout", () => tipOn(null));
document.addEventListener("scroll", () => { if (tipFor) showTip(); }, true);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") tipOn(null); });
