/* The settings page's classifiers section: who judges, one row per classifier, each one's own
   page, and the bar that saves the changes. The state comes from GET /classifiers and is
   drawn here. The draft holds what the owner has changed and not saved, in the shape POST
   /classifiers/save takes, and only what differs from the page. Names are prefixed cl,
   as the page shares one scope with the others. */
let clPage = null;          /* the state as the server last sent it */
let clView = null;          /* the file whose page is open, "new", or null for the list */
let clAdvOpen = false;      /* the open page's Advanced, kept across redraws */
let clDraft = null;         /* the unsaved changes, or null */
let clReply = null;         /* the last preview of the draft: changes, weaker and rows */
let clRefusal = "";         /* why the draft can't be saved, if it can't */
let clPending = false;      /* a preview or save is on its way */
let clSeq = 0;              /* the latest request; a reply to an older one is ignored */

async function loadClassifiers(){
  const page = await getJSON("/classifiers");
  if (!page) return notice("Couldn\u2019t load the classifiers. Open Settings again.", "bad");
  clPage = page;
  drawClassifiers();
}

/* draws the list, or the page of the classifier that is open; a page whose file is gone
   gives way to the list */
function drawClassifiers(){
  if (!clPage) return;
  el("cl-notices").replaceChildren(...clPage.notices.map((t) => make("p", "set-notice", t)));
  drawWho();
  const left = clPage.classifiers.filter(clLeftOver);
  setItems(el("cl-list"), clPage.classifiers.filter((row) => !clLeftOver(row)).map(clRow));
  setItems(el("cl-gone"), left.map(clGoneRow));
  el("cl-left").hidden = !left.length;
  if (clView && clView !== "new" && !clPageRow(clView)) clView = null;
  clShow();
}

/* puts the open view on screen. A half-filled new classifier is left as typed. */
function clShow(){
  el("cl-home").hidden = !!clView;
  el("cl-page").hidden = !clView;
  if (clView !== "new") el("cl-page").replaceChildren(...(clView ? clDetail(clPageRow(clView)) : []));
  else if (!el("cl-page").querySelector("#cl-new-form")) el("cl-page").replaceChildren(clNewScreen());
  clPaint();
}

/* opens a page, or the list for null, at its top and with the focus on its heading */
function clGo(view){
  clView = view; clAdvOpen = false;
  el("cl-page").replaceChildren();
  clShow();
  el("st-body").scrollTop = 0;
  (view ? el("cl-dname") : el("cl-new")).focus();
}

/* back to the list; what isn't saved is asked about first, and dropped */
async function clLeave(){
  if (clUnsaved()){
    const lost = clHalf() ? "The new classifier isn't made yet."
      : (clReply?.changes ?? []).join(" ");
    if (!await ask("Leave without saving?", lost, "Leave")) return;
  }
  clDrop();
  clGo(null);
}

function clBack(){
  const back = clButton("\u2039 All classifiers", clLeave);
  back.className = "link cl-back";
  return back;
}

/* the name a model goes by */
const clShort = (model) => model === "jev" ? "Jev" : model;

/* who an unset judge or backup asks */
const clUnset = (which) => `Not set (${clShort(clPage.unset[which])})`;

/* what "Same as the others" means now */
const clSame = () =>
  `Same as the others (${clShort(clDraft?.judge || clPage.judge || clPage.unset.judge)})`;

/* the judge and backup in config.yaml, whether a Jev key is in place, and the backup's
   use over the last week; the selects show the draft's choice when it has one */
function drawWho(){
  const {models, keyed, week} = clPage;
  clModels(el("cl-judge"), models, clDraft?.judge ?? clPage.judge, clUnset("judge"));
  clModels(el("cl-backup"), models, clDraft?.backup ?? clPage.backup, clUnset("backup"));
  el("cl-key").textContent = `Jev key: ${keyed ? "in place" : "none"}`;
  el("cl-week").textContent = week.runs
    ? `In the last 7 days the backup answered ${week.backup} of ${week.runs} runs.`
    : "No classifier has run in the last 7 days.";
}

/* a select of the models, its blank choice first; a model no longer listed stays shown */
function clModels(select, models, value, blank){
  const names = [...new Set(["", ...models, value])];
  select.replaceChildren(...names.map((name) => new Option(name ? clShort(name) : blank, name)));
  select.value = value;
}

/* one classifier in the list: its title and states, what it does, where it came from and
   who last answered, and the way into its page */
function clRow(row){
  const li = make("li", "cl-row"), what = make("div", "cl-what");
  li.dataset.file = row.file;
  what.append(clTitle("h4", row));
  if (row.says) what.append(make("p", "", row.says));
  if (row.unused) what.append(make("p", "set-notice", row.unused));
  else if (row.problem) what.append(make("p", "set-notice", `Until it is fixed, ${row.broken}`));
  const meta = make("p", "meta");
  if (row.origin !== "yours") meta.append(make("code", "set-raw", row.name), " \u00b7 ");
  meta.append(clFacts(row).join(" \u00b7 "));
  what.append(meta);
  const open = clButton("Open", () => clGo(row.file));
  open.setAttribute("aria-label", `Open ${row.title}`); open.dataset.key = row.file;
  li.append(what, open); return li;
}

/* a file of a package that is gone, which nothing uses: all there is to do is delete it */
const clLeftOver = (row) => row.removed && !row.watches.length;

function clGoneRow(row){
  const li = make("li", "cl-row"), what = make("div", "cl-what"), meta = make("p", "meta");
  li.dataset.file = row.file;
  meta.append(make("code", "set-raw", row.name), ` \u00b7 ${clOrigin(row.origin)}, which you removed`);
  what.append(make("h4", "cl-title", row.title), meta);
  if (row.unused) what.append(make("p", "set-notice", row.unused));
  const remove = clButton("Delete file", () => clDelete(row, "Delete this file?", "Delete"));
  remove.setAttribute("aria-label", `Delete the file for ${row.title}`);
  remove.dataset.key = row.file;
  li.append(what, remove); return li;
}

function clTitle(tag, row){
  const title = make(tag, "cl-title", row.title);
  title.append(...clBadges(row).map((text) => span("cl-badge", text)));
  return title;
}

const clOrigin = (origin) => origin === "yours" ? "Yours"
  : origin === "chief" ? "Comes with chief" : `From the ${origin} package`;

/* where a row came from, its own judge, its watches and who last answered */
function clFacts(row){
  const facts = [clOrigin(row.origin)];
  if (row.problem || row.unused) return facts;
  if (row.model) facts.push(`uses ${clShort(row.model)}, its own`);
  if (row.origin === "yours"){
    const n = row.watches.length;
    if (!n) return [...facts, "nothing uses it yet"];
    facts.push(`used by ${n === 1 ? "one watch" : `${n} watches`}`);
  }
  return [...facts, clLast(row.last)];
}

function clLast(last){
  if (!last) return "not run this week";
  if (last.model === null) return "nothing answered";
  return `${clShort(last.model)} ${last.backup ? "is standing in" : "answered"}`;
}

function clBadges(row){
  return [
    row.problem && "Can't be read",
    row.edited && !row.problem && "Your wording",
    row.by_hand && "Changed by hand",
    row.removed && "Package removed",
    row.update && "Newer version",
    row.added.length > 0 && "New check",
    row.origin === "yours" && !row.watches.length && !row.unused && "Not used",
    row.last?.model === null && "Nothing answered",
  ].filter(Boolean);
}

/* what is unusual about a classifier, in words: why it is broken and what stops with it,
   and a package that is gone */
function clStates(row){
  const bad = [row.unused, row.problem, row.problem && !row.unused && `Until it is fixed, ${row.broken}`];
  const news = [row.removed && "Its package is no longer installed."];
  return [["set-notice", bad], ["meta", news]].flatMap(([look, texts]) =>
    texts.filter(Boolean).map((text) => make("p", `${look} cl-state`, text)));
}

/* the checks an update added, pointed out until the owner has seen them; they run either
   way */
function clAdded(row){
  if (row.problem || row.unused || !row.added.length) return [];
  const part = make("section", "cl-part cl-added"), said = make("p", "");
  const one = row.added.length === 1;
  const who = row.origin === "chief" ? "chief" : "The package";
  const asked = row.added.map((name) =>
    `\u201c${row.checks.find((c) => c.name === name)?.ask ?? name}\u201d`).join(" ");
  said.append(make("strong", "",
    `${who} added ${one ? "a check, and it is" : "checks, and they are"} running. `),
    `${asked} ${one ? "It was" : "They were"} added to your version; your wording is unchanged.`);
  part.append(said, clButton("Got it", () => clSeen(row)));
  return [part];
}

async function clSeen(row){
  const failed = await postJSON("/classifiers/seen", {file: row.file, version: row.version});
  if (failed) notice(failed, "bad");
  await loadClassifiers();
  el("cl-dname")?.focus();
}

/* one classifier's page. A broken or unused file has only its states and, for one of the
   owner's, Delete. */
function clDetail(row){
  const mine = row.origin === "yours", name = clTitle("h3", row);
  name.id = "cl-dname"; name.tabIndex = -1;
  const from = make("p", "meta");
  if (mine) from.append("Yours. The name can\u2019t change: watches find it by name.");
  else from.append(make("code", "set-raw", row.name), ` \u00b7 ${clOrigin(row.origin)}`);
  const said = !mine && row.says ? [make("p", "", row.says)] : [];
  const top = [clBack(), name, ...said, from, ...clStates(row), ...clFiles(row), ...clAdded(row)];
  const bare = row.problem || row.unused;
  const editable = mine && !bare && !row.has_checks && row.labels.length > 0;
  const body = bare ? [] : [
    ...(editable ? [clUsedBy(row), clOwnFields(row)] : []),
    clJudge(row), ...clStrict(row),
    ...(row.name === "tool-approval" ? [make("p", "meta",
      "Auto mode is turned on or off in each chat\u2019s settings, not here.")] : []),
  ];
  const end = mine || row.removed ? clRemoval(row) : [];
  return [...top, ...body, ...end, ...(editable || bare ? [] : [clAdvanced(row)])];
}

/* who judges this one, who last did, and what happens if nothing can answer */
function clJudge(row){
  const part = make("section", "cl-part"), pick = make("label", "cl-field"), judge = make("select");
  clModels(judge, clPage.models, clDraft?.classifiers[row.file]?.model ?? row.model, clSame());
  judge.onchange = () => clChange((d) => clPut(clEntry(d, row), "model", judge.value, row.model));
  pick.append("Model", judge);
  part.append(make("h4", "", "Who judges it"), pick,
    make("p", "meta", `Lately: ${clLast(row.last)}.`),
    make("p", "meta", `If nothing can answer, ${row.unanswered}`));
  return part;
}

/* the screen's one score, or one per check, under what a score means */
function clStrict(row){
  const sliders = row.screen
    ? [clSlider(row, "", {label: row.title, ask: row.screen.question, value: row.screen.value,
        shipped: row.screen.default}, ["blocks more", "blocks less"])]
    : row.checks.map((c) => clSlider(row, c.name, c, ["asks you more", "asks you less"]));
  const part = make("section", "cl-part");
  if (row.name === "memory-relevance") part.append(make("p", "meta cl-unscored",
    "A model without scores only says yes or no, so chief is told where notes are and never gets their text."));
  if (!sliders.length) return part.childElementCount ? [part] : [];
  const count = {7: "seven", 8: "eight"}[sliders.length] ?? sliders.length;
  part.append(make("h4", "", sliders.length > 1 ? `The ${count} checks` : "How strict"),
    make("p", "meta", "Jev scores each question from 0 to 1. A score at or above your number counts as a yes."),
    make("p", "meta cl-why"), ...sliders);
  return [part];
}

/* the wording: a warning first, then the body and one question per check. Nothing is
   added, removed or renamed here. */
function clAdvanced(row){
  const adv = make("details", "cl-adv"), drafted = clDraft?.classifiers[row.file];
  adv.open = clAdvOpen;
  adv.ontoggle = () => (clAdvOpen = adv.open);
  const risky = row.screen || row.checks.length > 0;
  const text = make("textarea"), body = make("label", "cl-field");
  text.value = drafted?.body ?? row.body; text.rows = 8;
  text.onchange = () => clChange((d) => clPut(clEntry(d, row), "body", text.value, row.body));
  body.append(row.checks.length > 1 ? "Instructions every check shares" : "What the judge is told", text);
  adv.append(make("summary", "", "Advanced"), make("p", "meta cl-adv-warn",
    "Once you change its wording, this classifier keeps your version through updates."
      + (risky ? " New wording can miss things." : "")), body);
  for (const check of row.checks) adv.append(clQuestion(row, check, drafted?.questions?.[check.name]));
  adv.append(make("p", "meta", `File: classifiers/${row.file}`));
  return adv;
}

/* one check's question; a change goes to the draft */
function clQuestion(row, check, drafted){
  const input = make("textarea", "cl-question"), line = make("label", "cl-field");
  input.rows = 3; input.value = drafted ?? check.question;
  input.onchange = () => clChange((d) =>
    clPut(clEntry(d, row).questions ??= {}, check.name, input.value, check.question));
  line.append(`Question: ${check.label}`, input);
  return line;
}

/* a changed copy: its difference from chief's wording, the way back to chief's, and for an
   update, keeping the owner's copy. Each one asks first. */
function clFiles(row){
  const missing = !row.version && row.origin !== "yours" && !row.removed;
  if (!row.edited && !missing) return [];
  const buttons = make("div", "cl-files");
  const back = row.update || missing ? "Use chief's version" : "Back to chief's wording";
  buttons.append(clButton(back, () => clAct("/classifiers/restore", row, back, row.version
    ? "Chief's wording replaces yours. Your copy is kept in classifiers/kept, which chief doesn't read."
    : "Chief's wording is laid down again.")));
  if (row.update && !row.problem) {
    buttons.append(clButton("Keep mine", () => clAct("/classifiers/keep", row, "Keep mine",
      "Chief's new wording is set aside and your copy stays as it is. Chief stops asking about this update until core ships another.")));
  }
  return [...(row.diff ? [make("pre", "cl-diff", row.diff)] : []), buttons];
}

/* a button that does `onclick`; a plain button, so it never submits a form */
function clButton(text, onclick){
  const button = make("button", "box", text);
  button.type = "button"; button.onclick = onclick;
  return button;
}

/* a file action the owner confirms first. A refusal is shown, and the page reloads, which
   leaves the draft for the owner to undo. */
async function clAct(url, row, action, body){
  if (!await ask(`${action}?`, body, action)) return;
  const failed = await postJSON(url, {file: row.file, version: row.version});
  if (failed) { notice(failed, "bad"); return loadClassifiers(); }
  return clFileChanged(row.file);
}

/* a file changed on disk: the page reloads, and the draft's entry for that file goes, as its
   version no longer holds */
async function clFileChanged(file){
  await loadClassifiers();
  if (!clDraft) return;
  delete clDraft.classifiers[file];
  clChange(() => {});
}

/* a range and a number that show one score, with its shipped value and Reset. The draft
   takes a value when the owner lets go of the range or leaves the number. */
function clSlider(row, name, {label, ask, value: page, shipped}, [more, less]){
  const wrap = make("div", "cl-slider");
  const range = make("input"), number = make("input"), reset = make("button", "box", "Reset");
  range.type = "range"; number.type = "number"; reset.type = "button";
  Object.assign(range, {min: 0.05, max: 0.95, step: 0.01});
  Object.assign(number, {min: 0.05, max: 0.95, step: 0.01});
  range.setAttribute("aria-label", label);
  number.setAttribute("aria-label", `${label} number`);
  reset.setAttribute("aria-label", `Reset ${label} to ${shipped.toFixed(2)}`);
  range.value = number.value = clDrafted(row, name) ?? page;
  range.oninput = () => (number.value = range.value);
  range.onchange = () => clSetThreshold(row, name, Number(range.value), page);
  number.onchange = () => {
    if (Number.isNaN(number.valueAsNumber)) return (number.value = range.value);
    const value = clRound(Math.min(0.95, Math.max(0.05, number.valueAsNumber)));
    range.value = number.value = value;
    clSetThreshold(row, name, value, page);
  };
  reset.onclick = () => {
    range.value = number.value = shipped;
    clSetThreshold(row, name, shipped, page);
  };
  const ends = make("p", "meta cl-ends");
  ends.append(span("", `\u25c2 ${more}`), span("", `${less} \u25b8`));
  wrap.append(span("cl-q", ask), range, number, reset, ends,
    span("meta", `Shipped ${shipped.toFixed(2)}`));
  return wrap;
}

const clRound = (n) => Math.round(n * 100) / 100;

/* the draft's threshold for a row: the screen's, or a check's by name; undefined if none */
function clDrafted(row, name){
  const entry = clDraft?.classifiers[row.file];
  return name ? entry?.thresholds?.[name] : entry?.threshold;
}

function clSetThreshold(row, name, value, page){
  clChange((d) => {
    const entry = clEntry(d, row);
    if (name) clPut(entry.thresholds ??= {}, name, value, page);
    else clPut(entry, "threshold", value, page);
  });
}

/* the one way to change the draft: make it if needed, apply `edit`, drop what is back at
   the page's value, and preview what is left */
function clChange(edit){
  clDraft ??= {config_version: clPage.config_version, classifiers: {}};
  edit(clDraft);
  clTidy();
  if (clDraft) clPreview();
  else clDrop();
}

/* holder[key] takes the value, or loses the key when the value is the page's, so the
   draft holds only changes */
function clPut(holder, key, value, page){
  if (value === page) delete holder[key];
  else holder[key] = value;
}

/* a row's entry in the draft, which keeps the row's version from its first change */
function clEntry(d, row){
  return (d.classifiers[row.file] ??= {version: row.version});
}

/* an entry with nothing left in it goes, and so does the draft when nothing is left */
function clTidy(){
  for (const [file, entry] of Object.entries(clDraft.classifiers)) {
    for (const key of ["thresholds", "questions"]) {
      if (entry[key] && !Object.keys(entry[key]).length) delete entry[key];
    }
    if (Object.keys(entry).length === 1) delete clDraft.classifiers[file];
  }
  const changed = "judge" in clDraft || "backup" in clDraft
    || Object.keys(clDraft.classifiers).length > 0;
  if (!changed) clDraft = null;
}

/* forgets the draft and its preview, ignores any reply still on its way, and repaints */
function clDrop(){
  clDraft = null; clReply = null; clRefusal = ""; clPending = false; clSeq++;
  clPaint();
}

/* whether there is something typed or changed that nobody has saved */
const clUnsaved = () => clDraft !== null || clHalf();

/* whether Settings may close: what is unsaved is asked about first, and dropped when the
   owner agrees to leave. The section opens on its list again. */
function mayLeaveSettings(){
  if (prUnsaved() && !confirm("Leave Settings without saving your profile changes?")) return false;
  if (clUnsaved() && !confirm("Leave Settings without saving your classifier changes?")) return false;
  if (pfUnsaved() && !confirm("Leave Settings without saving your Soul or instructions?")) return false;
  prDrop(); clDrop(); pfDrop();
  clView = null;
  if (clPage) drawClassifiers();
  return true;
}

window.addEventListener("beforeunload", (e) => { if (clUnsaved()) e.preventDefault(); });

/* asks the server what the draft would do; a reply to an older request is ignored */
async function clPreview(){
  const seq = ++clSeq;
  clPending = true; clRefusal = ""; clPaint();
  let reply = null;
  const failed = await postJSON("/classifiers/preview", clDraft,
    (text) => { reply = JSON.parse(text); });
  if (seq !== clSeq) return;
  clPending = false;
  if (failed) clRefusal = failed;
  else clReply = reply;
  clPaint();
}

function clPaint(){ clPaintBar(); clPaintGrey(); }

/* the bar lists what the preview says the draft changes; a refusal, or the weaker
   sentences, go in its note, and a weaker draft's Save reads "Save anyway" */
function clPaintBar(){
  el("cl-bar").hidden = !clDraft || clView === "new";
  el("cl-changes").replaceChildren(...(clReply?.changes ?? []).map((text) => make("li", "", text)));
  const note = clRefusal || (clReply?.weaker ?? []).join("\n");
  el("cl-bar-note").textContent = note;
  el("cl-bar-note").hidden = !note;
  el("cl-save").textContent = clReply?.weaker.length ? "Save anyway" : "Save";
  el("cl-save").disabled = !clReply || clPending || !!clRefusal;
}

/* a score means nothing where its judge gives none, so the open page's sliders grey out */
function clPaintGrey(){
  const row = clPage && clView && clPageRow(clView);
  if (!row) return;
  const {scored} = clReply?.rows[row.file] ?? row, page = el("cl-page");
  for (const input of page.querySelectorAll(".cl-slider :is(input,button)")) input.disabled = !scored;
  for (const note of page.querySelectorAll(".cl-unscored")) note.hidden = scored;
  const why = page.querySelector(".cl-why");
  if (why) {
    why.hidden = scored;
    why.textContent = clPage.keyed ? "Its judge gives no scores."
      : "Scores need the Jev key, which isn't set.";
  }
}

function clPageRow(file){
  return clPage.classifiers.find((row) => row.file === file);
}

function clUndo(){
  clDrop();
  loadClassifiers();
}

/* saves the draft with its weaker changes agreed to. The server answers with the weaker
   sentences, saving nothing, when they are not agreed; with the reason when the page has
   moved, and then the draft stays for the owner to undo. */
async function clSave(){
  clSeq++; clPending = true; clPaintBar();
  let asked = "";
  const failed = await postJSON("/classifiers/save",
    {...clDraft, agreed: clReply.weaker.join("\n")}, (text) => { asked = text; });
  clPending = false;
  if (failed) { clRefusal = failed; clPaint(); return loadClassifiers(); }
  if (asked) { clReply = {...clReply, weaker: asked.split("\n")}; return clPaint(); }
  clDrop();
  loadClassifiers();
}

el("cl-judge").onchange = () => clChange((d) => clPut(d, "judge", el("cl-judge").value, clPage.judge));
el("cl-backup").onchange = () => clChange((d) => clPut(d, "backup", el("cl-backup").value, clPage.backup));
el("cl-undo").onclick = clUndo;
el("cl-save").onclick = clSave;
el("cl-new").onclick = () => { clForm = clBlank(); clGo("new"); };
