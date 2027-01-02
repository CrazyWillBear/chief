/* The open chat's settings, or the open squad's (squad_page.js), in a panel beside it,
   and the mark of its permission groups in the header. The panel stays open from chat to chat, and each change is saved as it
   is made. Only the instructions have a Save: until then this browser keeps what was
   typed, and the panel's icon says so. What must be agreed to first is asked in the
   panel, where the change was made. */
const panel = el("chat-panel"), panelBody = el("cp-body"), panelIcon = el("policy-btn"),
  instructionsBox = el("cp-instructions"), limitBox = el("cp-limit");
const LEVELS = {main: "cp-main", tools: "cp-tools"};
const EFFORTS = ["low", "medium", "high", "xhigh", "max", "off"];
let panelView = null;    /* the open chat's settings as last read, with all the groups */
let panelSig = "";       /* what the panel last drew */
let panelAsked = 0;      /* the newest read: an older answer changes nothing */
let panelStale = false;  /* a redraw is due: only a read that has drawn clears it */
let panelFailed = false;  /* the newest read got no answer */
let panelLevel = "main";
let panelSeat = "";      /* the chat and squad its "Reach me through" was read for */
let panelWaits = null;   /* the change that waits for a yes; see waitForYes */

/* ---- opening, closing and its levels ---- */
const phone = matchMedia("(max-width:760px)"), tight = matchMedia("(max-width:1100px)");
/* the chat list is a drawer when there is no room for it. On a phone the panel covers
   the page, so nothing behind it takes the focus */
function fitPage(){
  const narrow = phone.matches || (tight.matches && !panel.hidden);
  const covers = phone.matches && !panel.hidden;
  document.documentElement.classList.toggle("narrow", narrow);
  if (!narrow) closeDrawer();
  for (const id of ["buffers", "topbar", "sp-waiting", "scroll", "squadpage", "jump",
    "sp-jump", "shelf", "sheet", "cbar", "f"])
    el(id).inert = covers;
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
  otherFor = null;
  panel.hidden = true; panelSeat = ""; polThread = null;  /* read again on opening */
  panelWaits = null; closePicker();
  el("pane").classList.remove("with-panel");
  fitPage(); renderPanelIcon(); seePosts();
}
function leavePanel(){ closePanel(); panelIcon.focus(); }

function showLevel(level){
  panelLevel = level;
  for (const [name, id] of Object.entries(LEVELS)) el(id).hidden = name !== level;
  el("cp-back").hidden = level === "main"; panel.classList.toggle("deeper", level !== "main");
  panelWaits = null; closePicker(); nameRename(false); titlePanel();
}
const panelTitle = () => state.page ? "Squad " + state.page : threadTitle(state.current);
function titlePanel(){
  const title = panelTitle(), deeper = panelLevel !== "main";
  panel.setAttribute("aria-label", `Settings for ${title}`);
  el("cp-title").textContent = deeper ? "Tools" : title; el("cp-title").title = title;
  el("cp-rename").hidden = deeper || !!state.page || state.current === "web:main"
    || !ownView();
}
/* the tools level; `search` looks for one at once */
function openTools(search = ""){
  toolSearch = search; onlyChanged = false; shutInSearch.clear();
  showLevel("tools"); drawPanel(); panelBody.scrollTop = 0;
  (search ? setFilter : el("cp-back")).focus();
}
function goBack(){ showLevel("main"); drawPanel(); el("cp-each").focus(); }

panelIcon.onclick = () => panel.hidden ? openPanel() : closePanel();
el("rank").onclick = () => openPanel(el("cp-groups-h"));
el("cp-leave").onclick = leavePanel;
el("cp-back").onclick = goBack;
el("cp-each").onclick = () => openTools();
/* a dialog, a menu, the drawer or a list of completions takes its own Escape */
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || panel.hidden || e.defaultPrevented
    || document.querySelector("dialog[open], :popover-open:not(#tip)")) return;
  if (!el("cp-picker").hidden) closePicker(true);
  else if (panelWaits) answerNo();
  else if (!el("cp-name-form").hidden) nameRename(false, true);
  else if (panelLevel === "tools" && toolSearch){
    toolSearch = ""; drawPanel(); setFilter.focus();
  } else if (panelLevel !== "main") goBack();
  else leavePanel();
  e.preventDefault();
});

/* ---- the header ---- */
function renderPanelIcon(){
  panelIcon.hidden = el("rank").hidden = state.settings || !(state.page || state.current);
  if (panelIcon.hidden) return;  /* a page can open before the first chat does */
  const unsaved = !state.page && !!draftOf(state.current);
  const label = `Settings for ${panelTitle()}`;
  panelIcon.title = state.page ? "Squad settings" : "Chat settings";
  panelIcon.setAttribute("aria-label", unsaved ? `${label}. Not saved` : label);
  panelIcon.setAttribute("aria-expanded", String(!panel.hidden));
  el("unsaved").hidden = !unsaved;
  renderRank();
}
const ownView = () => panelView?.thread === state.current ? panelView : null;
const dotOf = (group, cls = "swatch") => {
  const dot = span(cls); dot.dataset.color = group.color; return dot;
};
/* the marks of a chat's permission groups: the top one named, the others that add to
   it as dots, and how many more there was no room for */
const rankNodes = (top, {dots, more}) => [dotOf(top, "swatch ringed"),
  span("rank-name", top.name), ...dots.map((g) => dotOf(g)),
  ...more ? [span("rank-more", `+${more}`)] : []];
function renderRank(){
  const mark = el("rank"), view = !state.page && ownView();
  mark.hidden = !view;
  if (!view) return;
  const {settings: {groups, other_people: others}, page} = view;
  const marks = rankMarks(page, groups.map((g) => g.name), others);
  mark.dataset.words = rankWords(page, groups);
  mark.setAttribute("aria-label", mark.dataset.words);
  mark.replaceChildren(...marks.top ? rankNodes(marks.top, marks)
    : [span("rank-name", "No permission group")]);
}

/* ---- reading and saving ---- */
/* reads the open chat's settings and draws them if they changed; `redraw` also takes
   back a choice that was refused */
async function loadPanel(redraw = false){
  const thread = state.current, asked = ++panelAsked;
  panelStale ||= redraw;
  if (el("cp-squad").hidden === !!state.page){  /* from a chat to a squad, or back */
    unsay(); panelStale = true; showLevel("main"); drawPanel();
  }
  if (state.page) return drawPanel();  /* its title: the squad may be another */
  if (state.settings || !thread) return;
  if (panelView?.thread !== thread){
    unsay();  /* its Undo would change the chat now in view */
    panelView = null; panelFailed = false; showLevel("main"); renderPanelIcon(); drawPanel();
  }
  if (sessionOf(thread)?.draft) return;
  const [settings, page] = await Promise.all([
    getJSON("/settings?thread=" + encodeURIComponent(thread)), getJSON("/permission-groups")]);
  if (asked !== panelAsked) return;
  panelFailed = !settings || !page;
  if (panelFailed) return drawPanel();
  panelView = {thread, settings, page};
  drawRuns();  /* a subagent's tool lists take their colors from these groups */
  /* a finished chat is in no list that gives its name */
  if (settings.name && chatNames.get(thread) !== settings.name){
    chatNames.set(thread, settings.name); renderHeader(); renderBuffers();
  }
  const sig = JSON.stringify([panelView, state.models, threadTitle(thread),
    !!sessionOf(thread)?.shielded]);
  if (sig === panelSig && !panelStale) return;
  panelSig = sig; panelStale = false; renderPanelIcon(); drawPanel();
}

/* the pill at the panel's end; `undo` puts back what was done */
let sayTimer;
function say(words, undo){
  const pill = el("cp-said"), back = undo && make("button", "link", "Undo");
  if (back){ back.type = "button"; back.onclick = undo; }
  pill.replaceChildren(span(null, words), ...back ? [back] : []);
  pill.classList.add("shown"); clearTimeout(sayTimer);
  sayTimer = setTimeout(() => pill.classList.remove("shown"), undo || words.length > 60 ? 8000 : 2500);
}
function unsay(){
  const pill = el("cp-said");
  clearTimeout(sayTimer); pill.classList.remove("shown"); pill.replaceChildren();
}

/* saves a change; whether it was saved. What the server wants agreed to first is asked
   at `where`, a place that askAt draws. `focus` is the data-key to go to once it is
   saved, `from` once it is not; `picked` is the choice that waits */
async function saveSetting(path, body, {said = "Saved", undo, ...at} = {}){
  const {thread} = panelView;
  let words = "";
  const reason = await postJSON("/settings/" + path, {thread, ...body},
    (text) => { words = text; });
  if (state.current !== thread || state.page) return !reason;
  panelWaits = null;
  if (words && !reason && path !== "autocompact"){
    /* the chat it is about is the one in view */
    waitForYes({...at, title: words.startsWith("Other people") ? "Give other people more?"
      : "Let commands go online without asking?", words: words.replace(thread, () => "this chat"),
    run: () => saveSetting(path, {...body, agreed: words}, {said, undo, ...at})});
    return false;
  }
  if (reason) notice(`Not saved: ${reason}`, "bad");
  else say(words || said, undo);
  await loadPanel(true);
  focusKey(reason ? at.from : at.focus);
  return !reason;
}

/* ---- a yes, asked where the change was made ---- */
function waitForYes(waits){
  panelWaits = waits; drawPanel();
  el("cp-alert").textContent = `${waits.title} ${waits.words}`;
  /* a choice stays under the hand that made it; what has no place of its own does not */
  if (!focusKey(waits.picked)) focusKey("ask-no");
  panel.querySelector(".cp-ask")?.scrollIntoView({block: "nearest"});
}
function answerNo(){
  const {from} = panelWaits; panelWaits = null; drawPanel(); focusKey(from);
}
function askAt(where){
  if (panelWaits?.where !== where) return [];
  const {title, words, yes = "Allow it", run} = panelWaits;
  const box = make("div", "cp-ask"), row = make("div", "row");
  const no = make("button", "cp-btn", "Cancel"), ok = make("button", "cp-btn on", yes);
  const name = make("strong", null, title), text = make("p", null, words);
  name.id = "cp-ask-title"; text.id = "cp-ask-words";
  box.setAttribute("role", "group");
  box.setAttribute("aria-labelledby", name.id); box.setAttribute("aria-describedby", text.id);
  no.type = ok.type = "button"; no.dataset.key = "ask-no"; ok.dataset.key = "ask-yes";
  no.onclick = answerNo;
  ok.onclick = () => { ok.disabled = true; run(); };
  row.append(no, ok); box.append(name, text, row); return [box];
}
const waitingFor = (where) => panelWaits?.where === where ? panelWaits.picked : null;

/* gives the focus to what has a data-key; whether there was one */
function focusKey(key){
  const target = key && !panel.hidden
    && panelBody.querySelector(`[data-key="${CSS.escape(key)}"]`);
  target?.focus({preventScroll: true}); return !!target;
}

/* ---- drawing ---- */
function drawPanel(){
  if (panel.hidden) return;
  const view = ownView(), inside = panel.contains(document.activeElement);
  const key = document.activeElement?.dataset?.key, place = panelBody.scrollTop;
  titlePanel();
  el("cp-made").textContent = "";
  el("cp-squad").hidden = !state.page;
  if (state.page){
    el("cp-notices").replaceChildren();
    for (const id of ["cp-none", "cp-main", "cp-tools"]) el(id).hidden = true;
    return;
  }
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
  drawName(settings, thread); drawChips(settings, page); drawEach(settings.tools);
  drawPermissions(settings, page); drawInstructions(); drawModel(settings);
  drawRules(settings); drawTools(settings, page); drawEnd(settings, thread);
  lockControls(settings);
  if (polThread !== thread) loadPolicy(thread);
  if (panelSeat !== `${thread}\n${settings.squad}`){
    panelSeat = `${thread}\n${settings.squad}`; loadProxy(thread);
  }
  panelBody.scrollTop = place;
  /* what had the focus was drawn again, or is gone, such as a group that was removed */
  if (inside && !panel.contains(document.activeElement) && !focusKey(key))
    el("cp-title").focus({preventScroll: true});
}

/* a finished chat changes nowhere; one whose file can't be used, not in what the file
   holds. policy.js sees to its own controls */
function lockControls({finished, locked}){
  for (const c of panel.querySelectorAll("input, select, textarea, button")){
    if (c.matches("#cp-squad *, #cp-leave, #cp-back, #cp-each, #cp-save, #cp-discard, "
      + "#set-filter, .cp-look, [id^=pol-]")) continue;
    const off = finished || (locked && !!c.closest("[data-file]"));
    if (c === instructionsBox) c.readOnly = off;
    else c.disabled = off || "off" in c.dataset;
  }
}

function drawName(settings, thread){
  const by = settings.made_by, squad = finishedOf(thread)?.squad ?? settings.squad;
  const made = [by && `Made by ${threadTitle(by)}`, squad && `${by ? "in" : "In"} squad ${squad}`]
    .filter(Boolean).join(", ");
  el("cp-made").textContent = panelLevel !== "main" ? threadTitle(thread)
    : [settings.other_people ? "Other people write here."
      : thread === "web:main" ? "Your main chat." : "Your chat.", made && made + "."]
      .filter(Boolean).join(" ");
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
/* one choice of a few, joined. `picked` waits for a yes, and `value` still counts */
function choice(name, label, options, value, pick){
  const box = make("div", "cp-seg"), picked = waitingFor(name);
  box.setAttribute("role", "radiogroup"); box.setAttribute("aria-label", label);
  for (const [option, words, full] of options){
    const item = make("label", "set-state"), input = make("input");
    const key = `${name}=${option}`;
    if (option === "ask") item.classList.add("asks");
    if (option === "off" || option === "no") item.classList.add("offs");
    if (picked === key) item.classList.add("waits");
    Object.assign(input, {type: "radio", name, value: option, checked: option === value,
      onchange: () => pick(option, {where: name, picked: key, focus: key,
        from: value === null ? key : `${name}=${value}`})});
    if (full) input.setAttribute("aria-label", full);
    input.dataset.key = key; item.append(input, span(null, words)); box.append(item);
  }
  return box;
}
/* the groups that give something, or `none` */
function fromGroups(page, names, none){
  if (!names.length) return [span(null, none)];
  return names.map((name) => {
    const from = span("cp-from");
    from.append(dotOf(page.groups.find((g) => g.name === name) ?? {}), name); return from;
  });
}
/* what was changed for this chat, with its way back */
function changedHere(words, undo, key, label){
  const line = span("cp-here"); line.append(span("cp-mark"), words);
  if (undo) line.append(" ", linkButton("Undo", undo, key, label));
  return line;
}

const PERMISSIONS = [
  ["chats", "Chats it can read", [["own", "Its own"], ["all", "All", "All chats"]]],
  ["internet", "Internet from the terminal", [["no", "No"], ["ask", "Ask"], ["yes", "Yes"]]],
  ["files", "Files it can reach", [["own", "Own folder"], ["any", "Any file"]]]];
/* what is missing where a permission does nothing, and the search that finds it */
const NO_TOOL = {internet: ["no terminal", () => toolTitle("shell")],
  files: ["no file tools", () => "file"]};
function drawPermissions(settings, page){
  setItems(el("cp-permissions"), PERMISSIONS.map(([name, title, options]) => {
    const {set, now, from, unset} = settings.permissions[name], where = "may " + name;
    const box = make("div", "cp-perm"), meta = make("p", "cp-meta");
    const save = (value, at) => saveSetting("permissions", {[name]: value}, at);
    const row = choice(where, title, options, unset ? null : now, save);
    box.append(make("h4", null, title), row, meta);
    if (unset){
      for (const input of row.querySelectorAll("input")) input.dataset.off = "";
      meta.append(unset); return box;
    }
    if (set) meta.append(changedHere("Changed here", () => save("",
      {where, focus: `undo ${name}`, from: `undo ${name}`}), `undo ${name}`,
    `Undo the change to ${title.toLowerCase()}`));
    else meta.append(...from.length ? [span(null, "From")] : [], ...fromGroups(page, from, "Default"));
    if (name in NO_TOOL && !isOn(settings, NEEDS[name])){
      const [missing, search] = NO_TOOL[name];
      const show = linkButton("Show the tool", () => openTools(search()), "show " + name);
      show.classList.add("cp-look"); box.classList.add("inert");
      const note = make("p", "cp-note", `Does nothing here: ${missing}. `); note.append(show);
      box.append(note);
    } else if (name === "files" && now === "own" && isOn(settings, NEEDS.internet))
      box.append(make("p", "cp-note", terminalNote(settings)));
    box.append(...askAt(where)); return box;
  }));
}

function drawModel(settings){
  const {default_model: usual, autocompact, profile} = settings;
  const choosing = choosingModel(), model = choosing ? null : settings.model;
  const effort = settings.effort;
  fillProfiles(el("cp-profile"), settings);
  const other = choosing || profilePicked(settings) === OTHER_MODEL;
  const words = other ? "" : changedWords(settings), here = el("cp-profile-here");
  here.hidden = !other && !words;
  here.replaceChildren(...other ? ["Only this chat. No profile changes."] : words
    ? [changedHere(words, () => saveSetting("undo", {},
      {said: "Undone", focus: "profile", from: "undo profile"}), "undo profile",
    `Undo the changes made to ${profile ?? settings.default_profile} here`)] : []);
  for (const [id, value] of [["cp-model", "model"], ["cp-effort", "effort"],
    ["cp-limit", "shortening size"]])
    el(id).closest("label").classList.toggle("changed",
      !other && changedValues(settings).includes(value));
  el("cp-window").textContent = settings.window ? `of ${shortTokens(settings.window)}` : "";
  el("cp-edit-profile").textContent = other ? "Profiles in Settings"
    : `Edit ${profile ?? settings.default_profile} in Settings`;
  const fill = (id, first, options, now) => {
    const all = now && !options.includes(now) ? [...options, now] : options;
    el(id).replaceChildren(new Option(first, ""), ...all.map((o) =>
      new Option(id === "cp-effort" ? capital(o) : o, o)));
    el(id).value = now ?? "";
  };
  fill("cp-model", choosing ? "Choose a model"
    : profile ? `From ${profile} (${usual})` : `The default (${usual})`, state.models, model);
  fill("cp-effort", profile && settings.profile_effort
    ? `The profile\u2019s (${settings.profile_effort})` : "The default", EFFORTS, effort);
  limitBox.placeholder = settings.profile_limit ?? "The default";
  /* a limit being typed stays, unless it is another chat's */
  const limit = autocompact ?? "", moved = limitBox.dataset.thread !== panelView.thread;
  if (moved || limitBox.value === limitBox.defaultValue) limitBox.value = limit;
  limitBox.defaultValue = limit; limitBox.dataset.thread = panelView.thread;
}
onChosen(el("cp-profile"), (value) => {
  /* the box's frame can be newer than what the panel last read */
  const body = profilePick(value, boxState ?? panelView.settings);
  if (body) saveSetting("profile", body); else drawPanel();
});
el("cp-edit-profile").onclick = () => {
  const {settings} = panelView;
  showProfile(profilePicked(settings) === OTHER_MODEL || choosingModel() ? null
    : settings.profile ?? settings.default_profile);
};
el("cp-model").onchange = (e) => saveSetting(...modelChange(e.target.value));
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
  li.append(span(null, rule), linkButton("Forget", () => saveSetting("forget", {rule, list}),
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
  const asks = panelWaits?.where === "delete";
  el("cp-delete").hidden = !can || asks; el("cp-kept").hidden = can;
  el("cp-kept").textContent = finished ? "Chief deletes this chat a week after it finished."
    : thread === "web:main" ? "Your main chat can\u2019t be deleted."
    : "This chat is guarded, so it can\u2019t be deleted.";
  setItems(el("cp-delete-ask"), askAt("delete"));
}
el("cp-delete").onclick = async () => {
  const thread = state.current, home = squadOf(state.squads, thread);
  /* a leader's chat is a question about its squad too, which has a dialog of its own */
  if (home?.leader === thread && home.members.length) return delBuf(thread);
  const got = await endingSchedules([thread]);
  if (!got || thread !== state.current) return;
  /* scheduled commands are a question with two yeses, in the dialog the list asks it in */
  if (got.commands) return delBuf(thread);
  waitForYes({where: "delete", from: "delete", title: `Delete \u201c${threadTitle(thread)}\u201d?`,
    words: deleteWords(thread, got.wakes), yes: "Delete",
    run: () => eraseChat(thread, got.ids)});
};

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
/* the count under an instructions box, and whether the server would refuse the text */
function instructionsCount(shown, before){
  /* counted as the server saves it, without blank space at either end */
  const size = [...shown.trim()].length;
  /* A file already over the cap takes an edit no longer than it. */
  const most = Math.max(INSTRUCTIONS_MAX, [...asTyped(before).trim()].length);
  return {words: `${size} of ${INSTRUCTIONS_MAX}`, over: size > most};
}
function drawInstructions(){
  const {thread, settings: {instructions: {text, problem}, finished}} = panelView;
  const draft = draftOf(thread), shown = asTyped(draft?.text ?? text);
  if (instructionsBox.value !== shown) instructionsBox.value = shown;
  const {words, over} = instructionsCount(shown, draft?.before ?? text);
  const changed = draft && draft.before !== text;
  el("cp-count").textContent = words
    + (over ? ", so it can\u2019t be saved" : draft ? ". Not saved" : "");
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
    say("Saved");
  }
  await loadPanel(true);
};
