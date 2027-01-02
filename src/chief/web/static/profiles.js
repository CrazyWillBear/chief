/* The settings page's Profiles section: a table whose rows open in place, one at a time.
   The open row holds a draft that waits for Save; the server checks all of it. */
let prPage = null;     /* the profiles as the server last sent them */
let prOpen = null;     /* the open row's name; "" for a new profile, null for none */
let prDraft = null;    /* what its fields hold */
let prBefore = null;   /* what they held when it was opened */
let prView = {};       /* the draft model's window, and where it shortens */
let prWarning = "";
let prSeq = 0;         /* the newest check; an older reply is dropped */

const prUnsaved = () => !!prDraft && prDirty(prDraft, prBefore);
const prProfile = (name) => prPage.profiles.find((p) => p.name === name);
function prDrop(){ prOpen = prDraft = prBefore = null; prWarning = ""; prSeq++; }
window.addEventListener("beforeunload", (e) => { if (prUnsaved()) e.preventDefault(); });

/* keeps a draft with changes; without them, the open row shows what was just read */
async function loadProfiles(){
  const page = await getJSON("/profiles");
  if (!page) return notice("Couldn\u2019t load the profiles. Open Settings again.", "bad");
  prPage = page;
  if (prOpen && !prProfile(prOpen)){
    if (prUnsaved()) notice(
      `${prOpen} was removed somewhere else, so your changes to it were dropped.`, "bad");
    prDrop();
  } else if (prOpen && !prUnsaved()) prFill(prProfile(prOpen));
  el("pr-notices").replaceChildren(...page.notices.map((t) => make("p", "set-notice", t)));
  el("pr-models").replaceChildren(...page.models.map((name) => new Option(name)));
  drawProfiles();
}

function prFill(profile){
  prOpen = profile.name;
  prDraft = prFields(profile); prBefore = prFields(profile);
  prView = profile.view;
}
/* Settings at one profile's open row, which a chat's panel links to; without a name,
   at the table */
async function showProfile(name){
  await openSettings("profiles");
  if (!name || !prPage || !prProfile(name)) return;
  if (prOpen !== name) prToggle(name);
  const row = el("pr-table")
    .querySelector(`[data-key="${CSS.escape("pr-open " + name)}"]`);
  row.closest("tbody").scrollIntoView({block: "start"});
  row.focus({preventScroll: true});
}
const prMayDiscard = () => !prUnsaved()
  || confirm(`Discard your changes to ${prOpen || "the new profile"}?`);

function prToggle(name){
  if (!prMayDiscard()) return;
  const shut = prOpen === name;
  prDrop();
  if (!shut) prFill(prProfile(name));
  drawProfiles();
}

function prNew(){
  if (!prMayDiscard()) return;
  prDrop();
  const from = prProfile(prPage.default);
  prOpen = "";
  prDraft = {name: "", model: from.model, effort: "", limit: ""};
  prBefore = {...prDraft}; prView = from.view;
  drawProfiles();
  el("pr-name").focus();
}
el("pr-new").onclick = prNew;

/* ---- the table ---- */
function drawProfiles(){
  if (!prPage) return;
  const head = make("thead"), row = make("tr");
  for (const title of ["Profile", "Model", "Effort", "Shorten chats at", "Chats"])
    row.append(Object.assign(make("th", null, title), {scope: "col"}));
  head.append(row);
  const rows = prPage.profiles.map(prRow);
  if (prOpen === "") rows.unshift(prRow(null));
  setItems(el("pr-table"), [head, ...rows]);
  if (prOpen !== null) prPaint();
}

function prBar(view){
  const bar = make("span", "pr-bar"), fill = make("i");
  bar.setAttribute("aria-hidden", "true"); bar.hidden = !view.window || !view.tokens;
  if (!bar.hidden) fill.style.width = `${prShare(view)}%`;
  bar.append(fill); return bar;
}

/* `profile` null: the one being made */
function prRow(profile){
  const name = profile?.name ?? "", open = prOpen === name;
  const body = make("tbody", open ? "is-open" : null), row = make("tr", "pr-row");
  const first = Object.assign(make("th"), {scope: "row"});
  const toggle = make("button", "link pr-toggle"); toggle.type = "button";
  toggle.dataset.key = "pr-open " + name; toggle.setAttribute("aria-expanded", String(open));
  toggle.innerHTML = FOLD_ICON; toggle.append(span(null, profile ? name : "New profile"));
  toggle.onclick = () => profile ? prToggle(name) : prMayDiscard() && prDiscard();
  first.append(toggle);
  if (profile && name === prPage.default) first.append(" ", span("pr-tag", "default"));
  if (open) first.append(" ", Object.assign(span("pr-unsaved", "Not saved"), {id: "pr-unsaved"}));
  row.append(first, ...prCells(profile));
  row.onclick = (e) => { if (!e.target.closest("button")) toggle.click(); };
  body.append(row);
  if (open){
    const wide = make("tr", "pr-ed"), cell = make("td"); cell.colSpan = 5;
    cell.append(prEditor(profile)); wide.append(cell); body.append(wide);
  }
  return body;
}

function prCells(profile){
  const cells = ["model", "effort", "limit", "chats"].map((key) => make("td", "pr-" + key));
  if (!profile) return cells;
  const [model, effort, limit, chats] = cells, view = profile.view;
  model.textContent = profile.model;
  effort.append(span("pr-only-phone", "effort "),
    view.sent ? profile.effort || "not set" : "none");
  limit.hidden = !prPage.shortens;
  if (view.tokens){
    const words = make("span");
    words.append(span("pr-only-phone", "shortens at "), make("strong", null, shortTokens(view.tokens)),
      span("meta", view.window ? ` of ${shortTokens(view.window)}` : " (window unknown)"));
    limit.append(words, prBar(view));
  }
  const count = profile.chats.length;
  chats.append(String(count), span("pr-only-phone", count === 1 ? " chat" : " chats"));
  return cells;
}

/* ---- the open row ---- */
function prField(id, label, value, set){
  const box = make("label", null, label), input = make("input");
  input.id = input.dataset.key = id; input.value = value; input.autocomplete = "off";
  input.oninput = () => { set(input.value); prPaint(); };
  box.append(input); return [box, input];
}
const prNote = (id, cls = "meta") => Object.assign(make("p", cls), {id});

function prEditor(profile){
  const form = make("form", "sp-form pr-form");
  form.onsubmit = (e) => { e.preventDefault(); prSave(); };
  const [nameBox] = prField("pr-name", "Name", prDraft.name, (v) => prDraft.name = v);
  const [modelBox, model] = prField("pr-model", "Model", prDraft.model,
    (v) => prDraft.model = v);
  model.setAttribute("list", "pr-models"); model.onchange = prCheck;
  const save = make("button", "box", "Save"); save.id = save.dataset.key = "pr-save";
  const discard = prButton("Discard", "pr-discard", prDiscard, "box");
  const acts = make("div", "pr-acts"); acts.append(save, discard);
  form.append(nameBox, modelBox, prNote("pr-holds"), prEffortRow(), ...prLimit(),
    make("p", "meta", "Changes reach its chats from their next reply."), acts);
  if (profile) form.append(...prUsedBy(profile), prActions(profile.name));
  return form;
}

function prEffortRow(){
  const set = make("fieldset", "pr-efforts"), row = make("div", "pr-choices");
  set.append(make("legend", null, "Default effort"), row, prNote("pr-noeffort"));
  for (const level of prEfforts(prDraft.effort)){
    const box = make("label"), radio = make("input");
    radio.type = "radio"; radio.name = "pr-effort"; radio.value = level;
    radio.dataset.key = "pr-effort " + level; radio.checked = level === prDraft.effort;
    radio.onchange = () => { prDraft.effort = level; prPaint(); };
    box.append(radio, span(null, level || "Not set")); row.append(box);
  }
  return set;
}

function prLimit(){
  const [box, input] = prField("pr-limit", "Shorten chats at", prDraft.limit,
    (v) => prDraft.limit = v);
  input.placeholder = "The default"; input.onchange = prCheck;
  input.setAttribute("aria-describedby", "pr-warning pr-help");
  const bar = make("div"); bar.id = "pr-window";
  const warning = prNote("pr-warning", "set-notice"); warning.setAttribute("role", "status");
  const help = prNote("pr-help"); help.textContent =
    "Tokens, like 300k, or a share of the window, like 40%. Empty takes the default\u2019s.";
  const parts = [box, bar, warning, help];
  for (const part of parts) part.hidden = !prPage.shortens;
  return parts;
}

function prButton(words, id, act, cls = "link"){
  const button = make("button", cls, words); button.type = "button";
  button.id = button.dataset.key = id; button.onclick = act; return button;
}

function prUsedBy(profile){
  const count = profile.chats.length, list = make("ul", "pr-users");
  for (const chat of profile.chats){
    const item = make("li", null, threadTitle(chat.thread));
    if (chat.own.length) item.append(" ", span("meta", "own " + chat.own.join(", ")));
    list.append(item);
  }
  return [make("h3", null, count ? `Used by ${count} chat${count === 1 ? "" : "s"}`
    : "No chat uses it"), list];
}

/* these act at once. The default one has no way to be deleted */
function prActions(name){
  const acts = make("div", "pr-acts");
  if (name !== prPage.default)
    acts.append(prButton("Make default", "pr-default", () => prMakeDefault(name)));
  acts.append(prButton("Duplicate", "pr-duplicate", () => prDuplicate(name)));
  if (name !== prPage.default)
    acts.append(prButton("Delete", "pr-delete", () => prDelete(name)));
  return acts;
}

/* brings the open row's words in step with the draft, without drawing it again, so
   what is being typed stays where it is */
function prPaint(){
  const changed = prOpen === "" || prUnsaved();
  el("pr-unsaved").hidden = !changed; el("pr-discard").hidden = !changed;
  el("pr-save").disabled = !changed; el("pr-save").classList.toggle("on", changed);
  el("pr-holds").textContent = prHolds(prDraft.model, prView);
  const sent = prView.sent !== false;
  for (const radio of document.getElementsByName("pr-effort")) radio.disabled = !sent;
  el("pr-noeffort").textContent = sent ? "" : noEffort(prDraft.model);
  const words = make("p", "meta pr-ends");
  if (prView.tokens) words.append(span(null, `Shortened at ${shortTokens(prView.tokens)}`),
    span(null, prView.window ? `at most ${shortTokens(prView.most)}` : ""));
  el("pr-window").replaceChildren(prBar(prView), words);
  el("pr-warning").textContent = prWarning; el("pr-warning").hidden = !prWarning;
}

/* asks what saving this model and limit would do. A limit too high shows lowered in the
   preview and warning only: the typed one stays, for a bigger model tried next */
async function prCheck(){
  const seq = ++prSeq, sent = {was: prOpen, model: prDraft.model, limit: prDraft.limit};
  let reply = null;
  const reason = await postJSON("/profiles/check", sent, (t) => { reply = JSON.parse(t); });
  if (seq !== prSeq) return;
  if (reason) return notice(reason, "bad");
  prView = reply; prWarning = reply.warning || reply.problem;
  prPaint();
}

/* ---- saving, and what acts at once ---- */
async function prSave(agreed = ""){
  prSeq++;
  const {model, effort, limit} = prBefore, sent = {...prDraft};
  let warning = "", question = "";
  const reason = await postJSON("/profiles/save",
    {was: prOpen, ...sent, before: {model, effort, limit}, agreed},
    (t, asks) => { if (asks) question = t; else warning = t; });
  if (reason) return notice(reason, "bad");
  if (question){
    if (await ask(`Rename ${prOpen}?`, question, "Rename") && prDraft) return prSave(question);
    return notice("Nothing was changed.");
  }
  prDrop(); prOpen = sent.name.trim();
  await loadProfiles();
  prWarning = warning;
  if (prOpen) prPaint();
  notice(warning || "Saved. It applies from each chat\u2019s next reply.");
}

async function prDiscard(){
  const name = prOpen;
  prDrop(); prOpen = name || null;
  await loadProfiles();
}

async function prMakeDefault(name){
  const reason = await postJSON("/profiles/default", {name});
  if (reason) return notice(reason, "bad");
  await loadProfiles();
  el("pr-duplicate")?.focus();  /* its own button is gone */
}

/* opens the copy, unless that would drop changes */
async function prDuplicate(name){
  let copy = "";
  const reason = await postJSON("/profiles/duplicate", {name}, (t) => { copy = t; });
  if (reason) return notice(reason, "bad");
  if (!prUnsaved()){ prDrop(); prOpen = copy; }
  await loadProfiles();
}

async function prDelete(name){
  const reason = await sendAgreed("/profiles/delete", {name},
    () => `Delete ${name}?`, "Delete", "Nothing was changed.");
  if (reason) return notice(reason, "bad");
  prDrop();
  await loadProfiles();
  el("pr-new").focus();
}
