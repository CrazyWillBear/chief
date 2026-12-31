/* The classifiers tab's own classifiers: the editor for a new one or one of the owner's, the
   Delete that asks first, and the request that asks chief for a watch on one. The editor
   saves at once. Names are prefixed cl, as the page shares one scope with the others. */
let clEditing = null;   /* the row in the editor, or null for a new classifier */

/* what a row gets for its owner: who uses it, a request for a watch while nothing does,
   and Edit and Delete. A row a removed package left gets Delete only,
   and so does one the editor can't change: a broken one, or one with checks. */
function clOwn(row){
  if (row.origin !== "yours" && !row.removed) return [];
  const buttons = make("div", "cl-files"), out = [];
  if (row.watches.length) out.push(make("p", "meta", `Used by ${row.watches.join(", ")}.`));
  else if (row.origin === "yours") {
    out.push(make("p", "meta", "Nothing uses it yet."));
    if (row.request) buttons.append(clButton("Ask chief for a watch", () => clAskWatch(row.request)));
  }
  if (row.origin === "yours" && !row.problem && !row.has_checks) buttons.append(clButton("Edit", () => clOpenDialog(row)));
  buttons.append(clButton("Delete", () => clDelete(row)));
  return [...out, buttons];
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

/* the editor, blank for a new classifier and filled from the row for one of the owner's */
function clOpenDialog(row){
  clEditing = row;
  el("cl-dialog-title").textContent = row ? `Edit ${row.name}` : "New classifier";
  el("cl-name").value = row?.name ?? "";
  el("cl-name").readOnly = !!row;
  el("cl-ask").value = row ? row.body.trim() : "";
  el("cl-answers").value = (row?.labels ?? []).join("\n");
  clModels(el("cl-own-judge"), clPage.models, row?.model ?? "", "Same as the others");
  clYesChoices(row?.counts_as_yes ?? "");
  el("cl-problem").hidden = true;
  el("cl-dialog").showModal();
}

const clAnswers = () => el("cl-answers").value.split("\n").map((a) => a.trim()).filter(Boolean);
const clPicked = () => el("cl-yes").querySelector("input:checked")?.value ?? "";

/* one radio per answer, each labelled as the one that counts as yes; the one picked stays
   picked while it is still an answer */
function clYesChoices(yes){
  const answers = clAnswers(), picked = answers.includes(yes) ? yes : answers[0];
  el("cl-yes").replaceChildren(make("legend", "", "Which answer counts as yes"),
    ...answers.map((answer) => {
      const label = make("label"), radio = make("input");
      radio.type = "radio"; radio.name = "cl-yes-pick"; radio.value = answer;
      radio.checked = answer === picked;
      label.append(radio, ` "${answer}" counts as yes`);
      return label;
    }));
}

/* a delete asks first, naming any watch it takes with it and saying a copy is kept */
async function clDelete(row){
  const said = await sendAgreed("/classifiers/delete", {file: row.file, version: row.version, agreed: ""},
    () => `Delete ${row.name}?`, "Delete it", "Nothing was deleted.");
  if (said) return notice(said);
  return clFileChanged(row.file);
}

el("cl-new").onclick = () => clOpenDialog(null);
el("cl-cancel").onclick = () => el("cl-dialog").close();
el("cl-answers").oninput = () => clYesChoices(clPicked());
el("cl-form").onsubmit = async (e) => {
  e.preventDefault();
  const edit = clEditing;
  const body = {question: el("cl-ask").value, answers: clAnswers(), yes: clPicked(),
    model: el("cl-own-judge").value,
    ...(edit ? {file: edit.file, version: edit.version} : {name: el("cl-name").value})};
  const failed = await postJSON(edit ? "/classifiers/edit" : "/classifiers/create", body);
  if (failed) { el("cl-problem").textContent = failed; el("cl-problem").hidden = false; return; }
  el("cl-dialog").close();
  if (edit) return clFileChanged(edit.file);
  return loadClassifiers();
};
