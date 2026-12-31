/* The classifiers of the owner's own: the question and answers, on the New classifier
   screen and on each one's page; what uses it; and the Delete that asks first. Making and
   deleting act at once; a changed one saves from the bar. Names are prefixed cl, as the
   page shares one scope with the others. */
const clBlank = () => ({name: "", q: "", a: ["Yes", "No"], yes: 0, model: ""});
let clForm = clBlank();   /* the New classifier screen as typed */

/* whether the New classifier screen holds something typed and not made */
const clHalf = () => clView === "new" && JSON.stringify(clForm) !== JSON.stringify(clBlank());

/* the question, the answers and which one is the yes. `form` is changed as the owner types
   and `changed` is called once a field is left. `used` names the watches on it. */
function clFields(form, used, changed, bad = {}){
  const question = make("textarea"), ask = make("label", "cl-field");
  question.id = "cl-ask"; question.rows = 2; question.value = form.q;
  question.placeholder = "Is a delivery late or moved?";
  question.oninput = () => (form.q = question.value);
  question.onchange = changed;
  ask.append("The question", question, ...(bad.q ? [make("span", "set-notice", bad.q)] : []),
    span("meta", "Asked about each new message a watch reads."));
  const answers = make("fieldset", "cl-answers");
  const draw = (focus) => {
    answers.replaceChildren(make("legend", "", "Answers"),
      make("p", "meta", `${used || "A watch"} wakes on the one that counts as yes.`),
      ...form.a.map((_, at) => clAnswer(form, at, draw, changed)),
      ...(bad.a ? [make("p", "set-notice", bad.a)] : []));
    if (form.a.length < 6) {
      const add = clButton("Add an answer", () => {
        form.a.push(""); changed(); draw(`[aria-label="Answer ${form.a.length}"]`);
      });
      add.className = "link"; answers.append(add);
    }
    if (focus) answers.querySelector(focus)?.focus();
  };
  draw();
  const box = make("div", "cl-form");
  box.append(ask, answers);
  return box;
}

/* one answer, the radio that makes it the yes, and Remove while there are more than two */
function clAnswer(form, at, draw, changed){
  const line = make("div", "cl-answer"), word = make("input"), yes = make("label", "cl-isyes");
  word.type = "text"; word.value = form.a[at];
  word.setAttribute("aria-label", `Answer ${at + 1}`);
  word.oninput = () => (form.a[at] = word.value);
  word.onchange = changed;
  const radio = make("input");
  radio.type = "radio"; radio.name = "cl-yes"; radio.checked = form.yes === at;
  const label = `Answer ${at + 1} counts as yes`;
  radio.setAttribute("aria-label", label);
  radio.onchange = () => { form.yes = at; changed(); draw(`[aria-label="${label}"]`); };
  yes.append(radio, "counts as yes");
  line.append(word, yes);
  if (form.a.length > 2) {
    const remove = clButton("Remove", () => {
      form.a.splice(at, 1); if (form.yes > at) form.yes--;
      changed(); draw('[aria-label="Answer 1"]');
    });
    remove.className = "link"; remove.disabled = form.yes === at;
    remove.setAttribute("aria-label", `Remove answer ${at + 1}`);
    if (remove.disabled) remove.title = "Mark another answer as the yes first";
    line.append(remove);
  }
  return line;
}

/* the fields of one of the owner's, filled from the draft or the file; a change goes to the
   draft, which drops all three once they are back to the file's */
function clOwnFields(row){
  const drafted = clDraft?.classifiers[row.file];
  const answers = [...(drafted?.answers ?? row.labels)];
  const form = {q: drafted?.body ?? row.body.trim(), a: answers,
    yes: answers.indexOf(drafted?.yes ?? row.counts_as_yes)};
  return clFields(form, row.watches.length ? clQuoted(row) : "", () => clChange((d) => {
    const entry = clEntry(d, row), yes = form.a[form.yes] ?? "";
    const same = form.q.trim() === row.body.trim() && yes === row.counts_as_yes
      && JSON.stringify(form.a) === JSON.stringify(row.labels);
    if (same) { delete entry.body; delete entry.answers; delete entry.yes; }
    else Object.assign(entry, {body: form.q, answers: [...form.a], yes});
  }));
}

/* the watches on a row by what the owner called them; each reads "#id description" */
const clQuoted = (row) => row.watches.map((w) => `\u201c${w.replace(/^#\d+ /, "")}\u201d`).join(" and ");

/* who uses one of the owner's, or the request for a watch while nothing does */
function clUsedBy(row){
  const part = make("section", "cl-part");
  if (row.watches.length) {
    part.append(make("h4", "", "Used by"), ...row.watches.map((w) => make("p", "", w)),
      make("p", "meta", "To change whose messages it reads, ask chief."));
    return part;
  }
  part.append(make("p", "", "Nothing uses it yet. It does nothing until a watch does."));
  if (row.request) part.append(clButton("Ask chief to watch with it", () => clAskWatch(row.request)),
    make("p", "meta", "Writes the message for you to send."));
  return part;
}

/* writes the request for a watch into the message box, for the owner to send. It goes to
   the main chat when the box is disabled, or when Settings opened before any chat did.
   Nothing is written while Settings stays open. */
function clAskWatch(request){
  const to = input.disabled || !state.current ? "web:main" : state.current;
  switchTo(to);
  if (state.settings || state.current !== to) return;
  input.value = input.value ? `${input.value}\n${request}` : request;
  fitInput(); input.focus();
}

/* Delete, for one of the owner's or one a removed package left */
function clRemoval(row){
  const button = clButton("Delete classifier", () => clDelete(row));
  button.classList.add("cl-delete");
  return [button, make("p", "meta", `File: classifiers/${row.file}`)];
}

/* a delete asks first, naming any watch it takes with it and saying a copy is kept */
async function clDelete(row, title = `Delete ${row.title}?`, action = "Delete it"){
  const said = await sendAgreed("/classifiers/delete", {file: row.file, version: row.version, agreed: ""},
    () => title, action, "Nothing was deleted.");
  if (said) return notice(said);
  return clFileChanged(row.file);
}

/* the name chief would give it: small letters, digits and hyphens, starting with a letter */
const clSlug = (s) => s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^[^a-z]+/, "")
  .slice(0, 40).replace(/-+$/, "");

function clNameProblem(typed){
  const name = clSlug(typed);
  if (!name) return "Give it a name, with letters or numbers.";
  const taken = name === "readme" || clPage.classifiers.some((row) => row.name === name);
  return taken ? `\u201c${name}\u201d is taken. Pick another name.` : "";
}

function clProblems(form){
  const answers = form.a.map((x) => x.trim().toLowerCase());
  return {q: form.q.trim() ? "" : "Write the question.",
    a: answers.includes("") ? "Fill in every answer, or remove the empty one."
      : new Set(answers).size < answers.length ? "Two answers are the same." : ""};
}

/* the New classifier screen; `tried` shows what is missing */
function clNewScreen(tried){
  const form = make("form");
  form.id = "cl-new-form"; form.noValidate = true; form.autocomplete = "off";
  const title = make("h3", "", "New classifier");
  title.id = "cl-dname"; title.tabIndex = -1;
  const name = make("input"), named = make("label", "cl-field"), line = span("meta", "");
  name.id = "cl-name"; name.maxLength = 40; name.value = clForm.name;
  line.id = "cl-name-line"; line.setAttribute("aria-live", "polite");
  const nameLine = () => {
    const slug = clSlug(clForm.name), bad = (tried || slug) && clNameProblem(clForm.name);
    line.textContent = bad || (slug ? `chief will call it ${slug}`
      : "Small letters, numbers and hyphens. It can\u2019t be changed later.");
    line.className = bad ? "set-notice" : "meta";
  };
  name.oninput = () => { clForm.name = name.value; nameLine(); };
  nameLine();
  named.append("Name", name, line);
  const judge = make("select"), pick = make("label", "cl-field");
  judge.id = "cl-own-judge";
  clModels(judge, clPage.models, clForm.model, clSame());
  judge.onchange = () => (clForm.model = judge.value);
  pick.append("Who judges it", judge);
  const problem = make("p", "set-notice");
  problem.id = "cl-problem"; problem.setAttribute("role", "alert"); problem.hidden = true;
  const done = make("div", "cl-done"), create = make("button", "box on", "Make classifier");
  create.id = "cl-own-save";
  done.append(clButton("Cancel", clLeave), create);
  form.append(clBack(), title,
    make("p", "", "A question chief asks about new messages. It does nothing until a watch uses it."),
    make("p", "meta", "For one watch you don\u2019t need this: tell chief \u201ctell me when \u2026\u201d in a chat. Make a classifier to word the question and its answers yourself, or to use it again."),
    named, clFields(clForm, "", () => {}, tried ? clProblems(clForm) : {}), pick, problem, done);
  form.onsubmit = (e) => { e.preventDefault(); clCreate(); };
  return form;
}

/* makes the classifier and opens its page; what is missing is shown on the screen */
async function clCreate(){
  const missing = clProblems(clForm);
  if (clNameProblem(clForm.name) || missing.q || missing.a) {
    el("cl-page").replaceChildren(clNewScreen(true));
    return el(clNameProblem(clForm.name) ? "cl-name" : "cl-ask").focus();
  }
  const name = clSlug(clForm.name);
  const failed = await postJSON("/classifiers/create", {name, question: clForm.q,
    answers: clForm.a, yes: clForm.a[clForm.yes].trim(), model: clForm.model});
  if (failed) { el("cl-problem").textContent = failed; el("cl-problem").hidden = false; return; }
  clForm = clBlank();
  await loadClassifiers();
  clGo(`${name}.md`);
  notice("Made. Nothing uses it yet.");
}
