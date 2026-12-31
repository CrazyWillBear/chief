/* The open chat's settings, in a panel beside it, and the mark of its permission groups
   in the header. The panel stays open from chat to chat, and each change is saved as it
   is made. Only the instructions have a Save: until then this browser keeps what was
   typed, and the panel's icon says so. */
const panel = el("chat-panel"), panelBody = el("cp-body"), panelIcon = el("policy-btn"),
  instructionsBox = el("cp-instructions"), limitBox = el("cp-limit");
const LEVELS = {main: "cp-main", tools: "cp-tools", add: "cp-picker"};
const EFFORTS = ["low", "medium", "high", "xhigh", "max", "off"];
const DECLINED = "Nothing was changed.";
let panelView = null;    /* the open chat's settings as last read, with all the groups */
let panelSig = "";       /* what the panel last drew */
let panelAsked = 0;      /* the newest read: an older answer changes nothing */
let panelStale = false;  /* a redraw is due: only a read that has drawn clears it */
let panelFailed = false;  /* the newest read got no answer */
let panelLevel = "main", panelFrom = null;  /* the button that opened the level */
let panelSeat = "";      /* the chat and squad its "Reach me through" was read for */

/* ---- opening, closing and its levels ---- */
const phone = matchMedia("(max-width:760px)"), tight = matchMedia("(max-width:1100px)");
/* the chat list is a drawer when there is no room for it. On a phone the panel covers
   the page, so nothing behind it takes the focus */
function fitPage(){
  const narrow = phone.matches || (tight.matches && !panel.hidden);
  const covers = phone.matches && !panel.hidden;
  document.documentElement.classList.toggle("narrow", narrow);
  if (!narrow) closeDrawer();
  for (const id of ["buffers", "topbar", "scroll", "f"]) el(id).inert = covers;
}
phone.onchange = tight.onchange = fitPage;
fitPage();

function openPanel(at){
  panel.hidden = false; el("pane").classList.add("with-panel");
  closeDrawer(); fitPage(); showLevel("main"); panelBody.scrollTop = 0;
  renderPanelIcon(); drawPanel(); loadPanel(true);
  (at ?? el("cp-title")).focus({preventScroll: true}); at?.scrollIntoView();
}
function closePanel(){
  if (panel.hidden) return;
  panel.hidden = true; panelSeat = ""; polThread = null;  /* read again on opening */
  el("pane").classList.remove("with-panel");
  fitPage(); renderPanelIcon();
}
function leavePanel(){ closePanel(); panelIcon.focus(); }

function showLevel(level){
  panelLevel = level;
  for (const [name, id] of Object.entries(LEVELS)) el(id).hidden = name !== level;
  el("cp-back").hidden = level === "main";
  nameRename(false); titlePanel();
}
function titlePanel(){
  const title = threadTitle(state.current);
  el("cp-title").textContent = {main: `Settings for ${title}`, tools: `Each tool in ${title}`,
    add: `Add a permission group to ${title}`}[panelLevel];
}
function goDeeper(level, from){
  panelFrom = from; showLevel(level); panelBody.scrollTop = 0; el("cp-title").focus();
}
function goBack(){ showLevel("main"); panelFrom?.focus(); }

panelIcon.onclick = () => panel.hidden ? openPanel() : closePanel();
el("rank").onclick = () => openPanel(el("cp-groups-h"));
el("cp-leave").onclick = leavePanel;
el("cp-back").onclick = goBack;
/* a dialog, a menu, the drawer or a list of completions takes its own Escape */
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || panel.hidden || e.defaultPrevented
    || document.querySelector("dialog[open], :popover-open:not(#tip)")) return;
  if (!el("cp-name-form").hidden) nameRename(false, true);
  else if (panelLevel !== "main") goBack();
  else leavePanel();
});

/* ---- the header ---- */
function renderPanelIcon(){
  panelIcon.hidden = el("rank").hidden = covered() || !state.current;
  if (panelIcon.hidden) return;  /* a page can open before the first chat does */
  const unsaved = !!draftOf(state.current);
  const label = `Settings for ${threadTitle(state.current)}`;
  panelIcon.title = "Chat settings";
  panelIcon.setAttribute("aria-label", unsaved ? `${label}. Not saved` : label);
  panelIcon.setAttribute("aria-expanded", String(!panel.hidden));
  el("unsaved").hidden = !unsaved;
  renderRank();
}
const ownView = () => panelView?.thread === state.current ? panelView : null;
const dotOf = (group, cls = "swatch") => {
  const dot = span(cls); dot.dataset.color = group.color; return dot;
};
function renderRank(){
  const mark = el("rank"), view = ownView();
  mark.hidden = !view;
  if (!view) return;
  const {settings: {groups}, page} = view;
  const {top, dots, more} = rankMarks(page, groups.map((g) => g.name));
  mark.dataset.words = rankWords(page, groups);
  mark.setAttribute("aria-label", mark.dataset.words);
  mark.replaceChildren(...top ? [dotOf(top, "swatch ringed")] : [],
    span("rank-name", top?.name ?? "No permission group"), ...dots.map((g) => dotOf(g)),
    ...more ? [span("rank-more", `+${more}`)] : []);
}

/* ---- reading and saving ---- */
/* reads the open chat's settings and draws them if they changed; `redraw` also takes
   back a choice that was refused */
async function loadPanel(redraw = false){
  const thread = state.current, asked = ++panelAsked;
  panelStale ||= redraw;
  if (covered() || !thread) return;
  if (panelView?.thread !== thread){
    panelView = null; panelFailed = false; showLevel("main"); renderPanelIcon(); drawPanel();
  }
  if (sessionOf(thread)?.draft) return;
  const [settings, page] = await Promise.all([
    getJSON("/settings?thread=" + encodeURIComponent(thread)), getJSON("/permission-groups")]);
  if (asked !== panelAsked) return;
  panelFailed = !settings || !page;
  if (panelFailed) return drawPanel();
  panelView = {thread, settings, page};
  /* a finished chat is in no list that gives its name */
  if (settings.name && chatNames.get(thread) !== settings.name){
    chatNames.set(thread, settings.name); renderHeader(); renderBuffers();
  }
  const sig = JSON.stringify([panelView, state.models, threadTitle(thread),
    !!sessionOf(thread)?.shielded]);
  if (sig === panelSig && !panelStale) return;
  panelSig = sig; panelStale = false; renderPanelIcon(); drawPanel();
}

/* whether it was saved; either way the owner is told, and the panel shows what counts */
async function saveSetting(path, body){
  const url = "/settings/" + path, sent = {thread: panelView.thread, ...body};
  let said = "Saved.";
  const reason = path === "autocompact"
    ? await postJSON(url, sent, (text) => { said = text; }) : await postAgreed(url, sent);
  if (reason) notice(reason === DECLINED ? reason : `Not saved: ${reason}`, "bad");
  else notice(said);
  await loadPanel(true);
  return !reason;
}

/* ---- drawing ---- */
function drawPanel(){
  if (panel.hidden) return;
  const view = ownView(), inside = panel.contains(document.activeElement);
  titlePanel();
  el("cp-none").hidden = !!view; el("cp-main").hidden = !view || panelLevel !== "main";
  el("cp-none").textContent = sessionOf(state.current)?.draft
    ? "This chat has no settings until its first message."
    : panelFailed ? "This chat\u2019s settings can\u2019t be read now."
    : "Reading this chat\u2019s settings\u2026";
  el("cp-notices").replaceChildren(
    ...(view?.settings.notices ?? []).map((t) => make("p", "set-notice", t)));
  if (!view) return;
  const {settings, page, thread} = view;
  if (settings.finished) el("cp-notices").append(make("p", "meta",
    "This chat is finished, so its settings can only be read."));
  drawName(settings, thread); drawGroupChips(settings, page); drawPicker(settings, page);
  drawPermissions(settings); drawInstructions(); drawModel(settings);
  drawRules(settings); drawTools(settings.tools); drawEnd(settings, thread);
  lockControls(settings);
  if (polThread !== thread) loadPolicy(thread);
  if (panelSeat !== `${thread}\n${settings.squad}`){
    panelSeat = `${thread}\n${settings.squad}`; loadProxy(thread);
  }
  /* what had the focus is gone, such as a group that was removed */
  if (inside && !panel.contains(document.activeElement)) el("cp-title").focus({preventScroll: true});
}

/* a finished chat changes nowhere; one whose file can't be used, not in what the file
   holds. policy.js sees to its own controls */
function lockControls({finished, locked}){
  for (const c of panelBody.querySelectorAll("input, select, textarea, button")){
    if (c.matches("#cp-each, #cp-save, #cp-discard, #set-filter, [id^=pol-]")) continue;
    const off = finished || (locked && !!c.closest("[data-file]"));
    if (c === instructionsBox) c.readOnly = off;
    else c.disabled = off || "off" in c.dataset;
  }
}

function drawName(settings, thread){
  const by = settings.made_by, main = thread === "web:main";
  const squad = finishedOf(thread)?.squad ?? settings.squad;
  el("cp-name").textContent = threadTitle(thread);
  el("cp-rename").hidden = main;
  el("cp-made").textContent = [by ? `Made by ${threadTitle(by)}`
    : main ? "Your main chat" : sessionOf(thread)?.channel === "imessage"
      ? "Began with a text message" : "Made by you",
  squad ? `in squad ${squad}` : "in no squad"].join(", ");
}
/* swaps the name for a box to change it in; `back` returns the focus */
function nameRename(on, back){
  el("cp-name-form").hidden = !on; el("cp-named").hidden = on;
  if (on){
    const box = el("cp-name-box");
    box.value = threadTitle(state.current); box.focus(); box.select();
  } else if (back) el("cp-rename").focus();
}
el("cp-rename").onclick = () => nameRename(true);
el("cp-name-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!await saveSetting("name", {name: el("cp-name-box").value})) return;
  nameRename(false, true); await loadSessions();
};

const linkButton = (words, act, key, label) => {
  const b = make("button", "link", words);
  b.type = "button"; b.onclick = act; b.dataset.key = key;
  if (label) b.setAttribute("aria-label", label);
  return b;
};
const removeGroup = (name) => saveSetting("groups", {remove: name});

function drawGroupChips(settings, page){
  const {groups} = settings, ranked = rankOf(page, groups.map((g) => g.name));
  const gone = groups.filter((g) => !ranked.some((r) => r.name === g.name));
  const chip = ({name, color, adds}) => {
    const li = make("li", "cp-chip"), dot = dotOf({color});
    li.classList.toggle("gone", !color);
    li.append(dot, span(null, name));
    if (!color) li.append(span("meta", "no longer exists"));
    else if (!adds) li.append(span("meta", "adds nothing"));
    li.append(linkButton("\u00d7", () => removeGroup(name), "remove " + name, `Remove ${name}`));
    return li;
  };
  setItems(el("cp-groups"), ranked.length || gone.length ? [...ranked, ...gone].map(chip)
    : [make("li", "meta", "None, so no tools come from groups.")]);
  el("cp-total").textContent = inTotal(page, settings);
  el("cp-steer").hidden = !settings.steer.length;
  setItems(el("cp-steers"), settings.steer.map(({group, tool, words}) => {
    const li = make("li", "cp-line");
    /* a tool switched on by itself stays when the groups go */
    const title = group ?? `${toolTitle(tool)}, set here`;
    const remove = () => group ? removeGroup(group) : setTool(tool, "default");
    li.append(span(null, `${title}: ${words.join(", ")}`), linkButton("Remove", remove,
      `steer ${group ?? tool}`, group ? `Remove ${group}` : `Undo the change to ${toolTitle(tool)}`));
    return li;
  }));
}

/* the groups the chat could still get, each with its color and what it gives */
function drawPicker(settings, page){
  const has = settings.groups.map((g) => g.name);
  const others = page.groups.filter((g) => !forSubagents(g) && !g.problem && !has.includes(g.name));
  setItems(el("cp-picker"), others.length ? others.map((group) => {
    const li = make("li"), pick = make("button", "cp-pick"), words = span("set-words");
    pick.type = "button"; pick.dataset.key = "add " + group.name;
    words.append(span("cp-pick-name", group.name), span("meta", groupSentence(page, group)));
    pick.append(dotOf(group), words); li.append(pick);
    pick.onclick = async () => {
      if (await saveSetting("groups", {add: group.name})) goBack();
    };
    return li;
  }) : [make("li", "meta", "This chat has every group there is.")]);
}
el("cp-add").onclick = (e) => goDeeper("add", e.currentTarget);
el("cp-each").onclick = (e) => {
  setFilter.value = ""; applyFilter(); goDeeper("tools", e.currentTarget);
};

/* what was changed for this chat, with its way back */
function changedHere(words, undo, key, label){
  const line = span("cp-from", words);
  if (undo) line.append(" ", linkButton("Undo", undo, key, label));
  return line;
}
const PERMISSIONS = [
  ["chats", "Chats it can read", [["own", "Its own"], ["all", "All chats"]]],
  ["internet", "Internet from the terminal", [["no", "No"], ["ask", "Ask"], ["yes", "Yes"]]],
  ["files", "Files it can reach", [["own", "Own folder"], ["any", "Any file"]]]];
function drawPermissions({permissions}){
  setItems(el("cp-permissions"), PERMISSIONS.map(([name, title, options]) => {
    const box = make("fieldset"), from = permissionFrom(permissions[name]);
    const save = (value) => saveSetting("permissions", {[name]: value});
    box.append(make("legend", null, title),
      choices("cp-" + name, options, permissions[name].now, save),
      changedHere(from.words, from.changed && (() => save("")), "undo " + name,
        `Undo the change to ${title.toLowerCase()}`));
    return box;
  }));
}

function drawModel(settings){
  const {model, default_model: usual, effort, autocompact} = settings;
  const fill = (id, first, options, now) => {
    const all = now && !options.includes(now) ? [...options, now] : options;
    el(id).replaceChildren(new Option(first, ""), ...all.map((o) =>
      new Option(id === "cp-effort" ? capital(o) : o, o)));
    el(id).value = now ?? "";
  };
  fill("cp-model", `The default (${usual})`, state.models, model);
  fill("cp-effort", "The default", EFFORTS, effort);
  /* a limit being typed stays, unless it is another chat's */
  const limit = autocompact ?? "", other = limitBox.dataset.thread !== panelView.thread;
  if (other || limitBox.value === limitBox.defaultValue) limitBox.value = limit;
  limitBox.defaultValue = limit; limitBox.dataset.thread = panelView.thread;
}
el("cp-model").onchange = (e) => saveSetting("model", {model: e.target.value});
el("cp-effort").onchange = (e) => saveSetting("effort", {effort: e.target.value});
/* Enter also fires the change */
limitBox.onchange = async () => {
  const {thread} = panelView, limit = limitBox.value;
  if (await saveSetting("autocompact", {limit}) && ownView()?.thread === thread
    && limitBox.value === limit) limitBox.value = limitBox.defaultValue;
};
el("cp-limit-form").onsubmit = (e) => e.preventDefault();

function ruleItem(rule, list){
  const li = make("li", "cp-line");
  li.append(span(null, rule), linkButton("\u00d7", () => saveSetting("forget", {rule, list}),
    `${list} ${rule}`, `Forget ${rule}`));
  return li;
}
function drawRules({always_here: always, ask_rules: asks, auto}){
  setItems(el("set-always"), always.map((rule) => ruleItem(rule, "allow")));
  setItems(el("set-ask-rules"), asks.map((rule) => ruleItem(rule, "ask")));
  el("set-always-block").hidden = !always.length; el("set-ask-block").hidden = !asks.length;
  el("set-auto").value = auto === null ? "" : String(auto);
}
el("set-auto").onchange = ({target: {value}}) =>
  saveSetting("auto", {auto: value === "" ? null : value === "true"});

function drawEnd({finished}, thread){
  const session = sessionOf(thread), can = !finished && !!session && deletable(session);
  el("cp-delete").hidden = !can; el("cp-kept").hidden = can;
  el("cp-kept").textContent = finished ? "Chief deletes this chat a week after it finished."
    : thread === "web:main" ? "Your main chat can\u2019t be deleted."
    : "This chat is guarded, so it can\u2019t be deleted.";
}
el("cp-delete").onclick = () => delBuf(state.current);

/* ---- the instructions ---- */
/* what was typed and not saved, by chat: {text, before}, where `before` is the file's
   text it was started from. Kept here too, for a browser that stores nothing */
const drafts = {};
const draftKey = (tk) => "instructions " + tk;
function draftOf(tk){
  if (!(tk in drafts)){
    try { drafts[tk] = JSON.parse(localStorage.getItem(draftKey(tk))); }
    catch { drafts[tk] = null; }  /* storage blocked, or not ours */
  }
  return drafts[tk];
}
function keepDraft(tk, draft){
  drafts[tk] = draft;
  try { localStorage.setItem(draftKey(tk), JSON.stringify(draft)); }
  catch { /* storage blocked or full: kept until the page is closed */ }
}
function dropDraft(tk){
  drafts[tk] = null;
  try { localStorage.removeItem(draftKey(tk)); } catch { /* storage blocked */ }
}

const INSTRUCTIONS_MAX = 8000;
const asTyped = (text) => text.replace(/\r\n?/g, "\n");  /* a text box never holds a \r */
function drawInstructions(){
  const {thread, settings: {instructions: {text, problem}, finished}} = panelView;
  const draft = draftOf(thread), shown = asTyped(draft?.text ?? text);
  if (instructionsBox.value !== shown) instructionsBox.value = shown;
  const size = [...shown].length, changed = draft && draft.before !== text;
  el("cp-count").textContent = `Chief reads this on every turn here. ${size} of `
    + `${INSTRUCTIONS_MAX} characters${size > INSTRUCTIONS_MAX ? ", so it can\u2019t be saved" : ""}.`
    + (draft ? " Not saved." : "");
  el("cp-discard").hidden = !draft; el("cp-save").disabled = finished || !draft;
  showProblem("cp-instructions-problem", changed
    ? "The file changed after you started typing. Copy your text, then discard it to see the file."
    : problem);
}
instructionsBox.oninput = () => {
  const {thread, settings: {instructions: {text}}} = panelView, typed = instructionsBox.value;
  const before = draftOf(thread)?.before ?? text;
  if (typed === asTyped(before) && before === text) dropDraft(thread);
  else keepDraft(thread, {text: typed, before});
  renderPanelIcon(); drawInstructions();
};
el("cp-discard").onclick = () => {
  dropDraft(panelView.thread); renderPanelIcon(); drawInstructions(); instructionsBox.focus();
};
el("cp-instructions-form").onsubmit = async (e) => {
  e.preventDefault();
  const {thread} = panelView, sent = draftOf(thread);
  if (!sent) return;
  const reason = await postJSON("/settings/instructions", {thread, ...sent});
  if (reason) notice(`Not saved: ${reason}`, "bad");
  else {
    const now = draftOf(thread);  /* typed on while it was being saved */
    if (now?.text === sent.text) dropDraft(thread);
    else if (now) keepDraft(thread, {...now, before: sent.text.trim()});
    notice("Saved the instructions.");
  }
  await loadPanel(true);
};
