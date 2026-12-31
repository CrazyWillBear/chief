/* The settings page's classifiers tab: who judges, one row per classifier, and the bar
   that saves the changes. The state comes from GET /classifiers and is drawn here. The
   draft holds what the owner has changed and not saved, in the shape POST
   /classifiers/save takes, and only what differs from the page. Names are prefixed cl,
   as the page shares one scope with the others. */
let clPage = null;          /* the state as the server last sent it */
const clOpen = new Set();   /* the rows whose details are open, kept across redraws */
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

function drawClassifiers(){
  if (!clPage) return;
  el("cl-notices").replaceChildren(...clPage.notices.map((t) => make("p", "set-notice", t)));
  drawWho();
  setItems(el("cl-list"), clPage.classifiers.map(clRow));
  clPaint();
}

/* the judge and backup in config.yaml, whether a Jev key is in place, and the backup's
   use over the last week; the selects show the draft's choice when it has one */
function drawWho(){
  const {models, keyed, week} = clPage;
  clModels(el("cl-judge"), models, clDraft?.judge ?? clPage.judge, "Not set");
  clModels(el("cl-backup"), models, clDraft?.backup ?? clPage.backup, "Not set");
  el("cl-key").textContent = `Jev key: ${keyed ? "in place" : "none"}`;
  el("cl-week").textContent = week.runs
    ? `In the last 7 days the backup answered ${week.backup} of ${week.runs} runs.`
    : "No classifier has run in the last 7 days.";
}

/* a select of the models, its blank choice first; a model no longer listed stays shown */
function clModels(select, models, value, blank){
  const names = [...new Set(["", ...models, value])];
  select.replaceChildren(...names.map((name) => new Option(name || blank, name)));
  select.value = value;
}

/* one classifier: a details box whose summary says what it decides, what a yes does,
   its real name, where it came from, who last answered and its states */
function clRow(row){
  const li = make("li", "cl-row"), box = make("details", "cl-box");
  li.dataset.file = row.file; box.open = clOpen.has(row.file);
  box.ontoggle = () => (box.open ? clOpen.add(row.file) : clOpen.delete(row.file));
  const sum = make("summary", "cl-sum");
  const yes = row.yes_does && row.origin !== "yours" ? `If yes: ${row.yes_does}` : row.yes_does;
  sum.append(span("cl-title", row.title), ...clBadges(row).map((text) => span("cl-badge", text)),
    ...[row.decides, yes].filter(Boolean).map((text) => span("meta cl-line", text)),
    make("code", "set-raw", row.name), span("meta", clOrigin(row.origin)),
    span("meta", clLast(row.last)));
  box.append(sum, clBody(row));
  li.append(box); return li;
}

const clOrigin = (origin) => origin === "yours" ? "Yours"
  : origin === "chief" ? "From chief" : `From ${origin}`;

function clLast(last){
  if (!last) return "Not run in the last 7 days";
  if (last.model === null) return "Nothing answered";
  return `Answered by ${last.model}${last.backup ? " (the backup)" : ""}`;
}

function clBadges(row){
  return [
    row.problem && "Broken",
    row.by_hand && "Changed by hand",
    row.removed && "Package removed",
    row.added.length > 0 && "New check",
    row.update && "Update",
    row.last?.model === null && "Nothing answered",
  ].filter(Boolean);
}

/* what is unusual about a row, in words: why it is broken and what stops with it, the
   checks an update added, and a package that is gone */
function clStates(row){
  const bad = [row.problem, row.problem && `Until it is fixed: ${row.unanswered}`];
  const news = [
    row.added.length > 0 && `Added by an update and in use: ${row.added.join(", ")}.`,
    row.removed && "Its package is no longer installed, so nothing uses this file.",
  ];
  return [["set-notice", bad], ["meta", news]].flatMap(([look, texts]) =>
    texts.filter(Boolean).map((text) => make("p", `${look} cl-state`, text)));
}

/* a row's states, judge, fallback sentence, thresholds and wording. A broken row has only
   its states and the way out: the restore or Delete. */
function clBody(row){
  const body = make("div", "cl-body"), judge = make("select"), pick = make("label");
  body.append(...clStates(row));
  if (row.problem) { body.append(...clFiles(row), ...clOwn(row)); return body; }
  clModels(judge, clPage.models, clDraft?.classifiers[row.file]?.model ?? row.model,
    "Same as the others");
  judge.onchange = () => clChange((d) => clPut(clEntry(d, row), "model", judge.value, row.model));
  pick.append("Judge for this one ", judge);
  const sliders = clSliders(row);
  body.append(pick, make("p", "meta", `Without an answer: ${row.unanswered}`),
    ...clFiles(row), ...clOwn(row), ...sliders);
  if (sliders.length) body.append(make("p", "meta cl-why"));
  body.append(clAdvanced(row));
  return body;
}

/* the wording: a warning first, then the body and one question per check. Nothing is
   added, removed or renamed here. */
function clAdvanced(row){
  const adv = make("details", "cl-adv"), drafted = clDraft?.classifiers[row.file];
  const risky = row.screen || row.checks.length > 0;
  const text = make("textarea");
  text.value = drafted?.body ?? row.body; text.rows = 6;
  text.setAttribute("aria-label", "Wording");
  text.onchange = () => clChange((d) => clPut(clEntry(d, row), "body", text.value, row.body));
  adv.append(make("summary", "", "Advanced"), make("p", "meta cl-adv-warn",
    "Once you change its wording, this classifier keeps your version through updates."
      + (risky ? " New wording can miss things." : "")), text);
  for (const check of row.checks) adv.append(clQuestion(row, check, drafted?.questions?.[check.name]));
  return adv;
}

/* one check's question; a change goes to the draft */
function clQuestion(row, check, drafted){
  const input = make("textarea", "cl-question"), line = make("label", "cl-q-line");
  input.rows = 3; input.value = drafted ?? check.question;
  input.setAttribute("aria-label", `${check.name} question`);
  input.onchange = () => clChange((d) =>
    clPut(clEntry(d, row).questions ??= {}, check.name, input.value, check.question));
  line.append(span("cl-name", check.name), input);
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

/* the screen's one threshold, or one per check */
function clSliders(row){
  if (row.screen) {
    return [clSlider(row, "", row.screen.value, row.screen.default, "",
      ["withholds more", "withholds less"])];
  }
  return row.checks.map((check) => clSlider(row, check.name, check.value, check.shipped,
    check.question, ["asks you more", "asks you less"]));
}

/* a range and a number that show one threshold, with its shipped value and Reset. The
   draft takes a value when the owner lets go of the range or leaves the number. */
function clSlider(row, name, page, shipped, question, [more, less]){
  const label = name || "Threshold", wrap = make("div", "cl-slider");
  const range = make("input"), number = make("input"), reset = make("button", "box", "Reset");
  range.type = "range"; number.type = "number"; reset.type = "button";
  Object.assign(range, {min: 0.05, max: 0.95, step: 0.01});
  Object.assign(number, {min: 0.05, max: 0.95, step: 0.01});
  range.setAttribute("aria-label", label);
  number.setAttribute("aria-label", `${label} number`);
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
  ends.append(span("", more), span("", less));
  wrap.append(span("cl-name", label), span("meta cl-q", question), range, number, reset, ends,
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

/* whether the classifiers tab holds changes nobody has saved */
const clDirty = () => clDraft !== null;

/* whether Settings may close: unsaved classifier changes are asked about first, and dropped
   when the owner agrees to leave */
function mayLeaveSettings(){
  if (!clDirty()) return true;
  if (!confirm("Leave Settings without saving your classifier changes?")) return false;
  clDrop();
  return true;
}

window.addEventListener("beforeunload", (e) => { if (clDirty()) e.preventDefault(); });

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
  el("cl-bar").hidden = !clDraft;
  el("cl-changes").replaceChildren(...(clReply?.changes ?? []).map((text) => make("li", "", text)));
  const note = clRefusal || (clReply?.weaker ?? []).join("\n");
  el("cl-bar-note").textContent = note;
  el("cl-bar-note").hidden = !note;
  el("cl-save").textContent = clReply?.weaker.length ? "Save anyway" : "Save";
  el("cl-save").disabled = !clReply || clPending || !!clRefusal;
}

/* a threshold means nothing where its judge gives no scores, so its sliders grey out */
function clPaintGrey(){
  for (const li of el("cl-list").children) {
    const seen = clReply?.rows[li.dataset.file] ?? clPageRow(li.dataset.file);
    for (const input of li.querySelectorAll(".cl-slider :is(input,button)")) input.disabled = !seen.scored;
    const why = li.querySelector(".cl-why");
    if (why) {
      why.hidden = seen.scored;
      why.textContent = clPage.keyed ? "Its judge gives no scores."
        : "Scores need the Jev key, which isn't set.";
    }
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
