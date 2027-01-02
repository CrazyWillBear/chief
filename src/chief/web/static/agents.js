/* The settings page's Agents section: a list of the agent files, and a dialog that edits
   one at a time. A file with an error is edited as its whole text. The server checks
   everything, and refuses a file that changed since the list was read. */
const agDialog = el("ag-dialog"), agName = el("ag-name"), agDescription = el("ag-description"),
  agInstructions = el("ag-instructions"), agModel = el("ag-model"), agText = el("ag-text");
const AG_SEEDED = "general.md";  /* the one chief puts back */
/* said when a name goes away */
const AG_UNTOUCHED = "Schedules and instructions that name";
let agPage = null;   /* the agents as the server last sent them */
let agWas = null;    /* the one being edited; null for a new one */
let agStart = "";    /* what the fields held when the dialog opened */

async function loadAgents(){
  const page = await getJSON("/agents");
  if (!page) return notice("Couldn\u2019t load the agents. Open Settings again.", "bad");
  agPage = page;
  setItems(el("ag-list"), page.agents.map(agRow));
}

/* the fields of a file the page only names, as "tools: a, b" */
const agExtra = (extra) => Object.entries(extra ?? {})
  .map(([key, value]) => `${key}: ${[value].flat().join(", ")}`).join("; ");
/* what an agent that names no group may use */
const agNoGroups = (agent) => agent?.extra?.tools
  ? "Only the tools the file names" : "Same as the chat";

function agRow(agent){
  const li = make("li"), words = make("div", "pg-words");
  words.append(make("h3", null, agent.name));
  if (agent.description) words.append(make("p", null, agent.description));
  if (agent.groups && !agent.problem) words.append(make("p", "meta",
    (agent.groups.length ? `Permission groups: ${agent.groups.join(", ")}` : agNoGroups(agent))
    + ` \u00b7 ${agent.model || "default profile"}`));
  if (Object.keys(agent.extra ?? {}).length)
    words.append(make("p", "meta", `The file also sets ${agExtra(agent.extra)}`));
  for (const text of [agent.problem, agent.locked])
    if (text) words.append(make("p", "set-notice", text));
  li.append(words);
  const button = (label, act) => {
    const b = make("button", "link", label); b.type = "button";
    b.setAttribute("aria-label", `${label} ${agent.name}`);
    b.dataset.key = `ag ${label} ${agent.file}`; b.onclick = act; li.append(b);
  };
  if (!agent.locked) button("Edit", () => editAgent(agent));
  button("Delete", () => agDelete(agent));
  return li;
}

function agFillGroups(agent){
  el("ag-groups").replaceChildren(...agPage.groups.map((name) => {
    const label = make("label"), box = make("input");
    box.type = "checkbox"; box.value = name; box.checked = !!agent?.groups?.includes(name);
    label.append(box, name); return label;
  }));
}

function agFillModels(chosen){
  const options = [new Option(`The default (${agPage.default})`, ""),
    ...agPage.profiles.map((name) => new Option(name, name))];
  if (chosen && !agPage.profiles.includes(chosen))
    options.push(new Option(`${chosen} (not a profile)`, chosen));
  agModel.replaceChildren(...options); agModel.value = chosen;
}

function editAgent(agent){
  agWas = agent;
  const broken = agent?.text != null;
  el("ag-title").textContent = agent ? `Edit ${agent.name}` : "New agent";
  el("ag-broken").textContent = broken ? agent.problem : ""; el("ag-broken").hidden = !broken;
  el("ag-text-row").hidden = !broken; el("ag-fields").hidden = broken;
  agText.value = agent?.text ?? "";
  agName.value = agent?.name ?? ""; agName.readOnly = agent?.file === AG_SEEDED;
  el("ag-name-note").hidden = !agName.readOnly;
  agDescription.value = agent?.description ?? "";
  agInstructions.value = agent?.instructions ?? "";
  el("ag-same-words").textContent = agNoGroups(agent);
  el(agent?.groups?.length ? "ag-own" : "ag-same").checked = true;
  agFillGroups(agent); agFillModels(agent?.model ?? "");
  const extra = agExtra(agent?.extra);
  el("ag-extra").textContent = extra
    && `The file also sets ${extra}. Saving keeps these; change them in the file.`;
  el("ag-extra").hidden = !extra;
  agPaint(); showProblem("ag-problem", null);
  agStart = JSON.stringify(agValues());
  agDialog.showModal(); el("ag-body").scrollTop = 0;
}

function agValues(){
  if (agWas?.text != null) return {text: agText.value};
  const own = el("ag-own").checked;
  return {name: agName.value, description: agDescription.value,
    instructions: agInstructions.value, model: agModel.value,
    groups: own ? [...el("ag-groups").querySelectorAll("input:checked")].map((b) => b.value) : []};
}

function agPaint(){
  el("ag-groups").hidden = !el("ag-own").checked;
  const {words, over} = instructionsCount(agInstructions.value, agWas?.instructions ?? "");
  el("ag-count").textContent = words + (over ? ", so it can\u2019t be saved" : "");
}
el("ag-cap").onchange = agPaint;
agInstructions.oninput = agPaint;

const agUnsaved = () => agDialog.open && JSON.stringify(agValues()) !== agStart;
function agClose(){
  if (!agUnsaved() || confirm("Discard your changes to this agent?")) agDialog.close();
}
window.addEventListener("beforeunload", (e) => { if (agUnsaved()) e.preventDefault(); });
agDialog.addEventListener("cancel", (e) => { e.preventDefault(); agClose(); });
el("ag-cancel").onclick = agClose;
el("ag-new").onclick = () => { if (agPage) editAgent(null); };

el("ag-form").onsubmit = async (e) => {
  e.preventDefault();
  const values = agValues();
  if (values.groups && el("ag-own").checked && !values.groups.length)
    return showProblem("ag-problem", "Tick a group, or choose the other choice.");
  const button = el("ag-save"); button.disabled = true;
  const reason = await postJSON("/agents/save",
    {file: agWas?.file ?? "", version: agWas?.version ?? "", ...values});
  button.disabled = false;
  showProblem("ag-problem", reason);
  if (!reason){
    const renamed = agWas && values.name !== undefined && values.name.trim() !== agWas.name;
    agDialog.close();
    notice("Saved. The agent\u2019s next run uses it." + (renamed
      ? ` ${AG_UNTOUCHED} \u201c${agWas.name}\u201d aren\u2019t changed.` : ""));
  }
  await loadAgents();
};

async function agDelete(agent){
  const words = agent.file === AG_SEEDED
    ? "chief puts its own copy back at the next start, without your changes. Until then, "
      + "a start that names no agent fails."
    : "Chats can\u2019t start it any more.";
  if (!await ask(`Delete ${agent.name}?`,
    `${words} ${AG_UNTOUCHED} it aren\u2019t changed.`, "Delete")) return;
  const reason = await postJSON("/agents/delete", {file: agent.file, version: agent.version});
  if (reason) notice(reason, "bad");
  await loadAgents();
  el("ag-new").focus();
}
