/* The settings page's General tab: the default model, the default effort and when chats
   are shortened, each saved on its own. Also the line in a chat's settings that says
   what the chat runs on. */
const GENERAL = ["model", "effort", "limit"];

/* a field shows the saved value, but keeps what was typed since the last one */
function fillDefault(field, value){
  if (field instanceof HTMLSelectElement && ![...field.options].some((o) => o.value === value))
    field.append(new Option(value));
  if (field.value === (field.dataset.saved ?? field.value)) field.value = value;
  field.dataset.saved = value;
}

async function loadGeneral(){
  const page = await getJSON("/general");
  if (!page) return notice("Couldn\u2019t load the defaults. Open Settings again.", "bad");
  const notes = generalNotes(page);
  el("gen-models").replaceChildren(...page.model.known.map((name) => new Option(name)));
  el("gen-limit-form").hidden = !page.limit;
  for (const name of GENERAL.filter((key) => page[key])){
    fillDefault(el("gen-" + name), page[name].value);
    el(`gen-${name}-note`).textContent = notes[name];
  }
}

for (const name of GENERAL)
  el(`gen-${name}-form`).onsubmit = async (e) => {
    e.preventDefault();
    const field = el("gen-" + name), sent = field.value;
    const reason = await postJSON("/general/" + name, {[name]: sent});
    if (reason) return notice(reason, "bad");
    field.dataset.saved = sent;
    notice("Saved. It applies from each chat\u2019s next reply.");
    await loadGeneral();
  };

wireTabs(el("st-tabs"), openTab);

/* drawn with the chat's settings panel */
async function loadRuns(tk){
  const line = el("pol-runs");
  if (line.dataset.thread !== tk) line.textContent = "";
  line.dataset.thread = tk;
  const runs = await getJSON("/general/chat?thread=" + encodeURIComponent(tk));
  if (runs && tk === state.current) line.textContent = chatRuns(runs);
}
