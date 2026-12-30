/* The chat's tools-and-rules panel: each tool On, Ask me each time or Off; the
   always-here rules to forget; the ask rules that take arguments; auto mode.
   The panel is for the chat it was opened for, whatever is selected later. */
const setPanel = el("tools-panel"), setTools = el("set-tools"),
  setFilter = el("set-filter"), setAlways = el("set-always"),
  setAskBlock = el("set-ask-block"), setAskRules = el("set-ask-rules"),
  setAuto = el("set-auto"), setNotices = el("set-notices");
const SET_STATES = [["on", "On"], ["ask", "Ask me each time"], ["off", "Off"]];
const STATE_TEXT = Object.fromEntries(SET_STATES);
let setThread = "";

function toolStates(tool){
  if (tool.fixed) return make("span", "set-fixed", STATE_TEXT[tool.state]);
  const states = make("div", "set-states");
  for (const [value, text] of SET_STATES){
    const label = make("label", "set-state"), input = make("input");
    input.type = "radio"; input.name = "set-" + tool.name; input.value = value;
    input.checked = tool.state === value;
    input.disabled = !tool.editable;
    input.onchange = () => saveSetting("/settings/tool", {tool: tool.name, state: value});
    label.append(input, make("span", null, text));
    states.append(label);
  }
  return states;
}

function toolRow(tool){
  const row = make("div", "set-row"), words = make("div", "set-words");
  row.dataset.name = tool.name;
  words.append(make("span", "set-name", toolTitle(tool.name)), make("code", "set-raw", tool.name));
  const note = [tool.note, takenBy(tool.holder)].filter(Boolean).join(" ");
  if (note) words.append(make("span", "set-note", note));
  row.append(words, toolStates(tool));
  return row;
}

function renderTools(tools){
  setTools.replaceChildren();
  for (const group of groupOrder(tools)){
    const section = make("section", "set-group");
    section.append(make("h3", null, group),
      ...tools.filter((tool) => tool.group === group).map(toolRow));
    setTools.append(section);
  }
  applyFilter();
}

function applyFilter(){
  for (const section of setTools.querySelectorAll(".set-group")){
    let any = false;
    for (const row of section.querySelectorAll(".set-row")){
      row.hidden = !matchesFilter(row.dataset.name, setFilter.value);
      any = any || !row.hidden;
    }
    section.hidden = !any;
  }
}

function ruleItem(rule, list){
  const item = make("li", "set-rule"), forget = make("button", "link", "×");
  forget.type = "button"; forget.title = `Forget ${rule}`;
  forget.setAttribute("aria-label", `Forget ${rule}`);
  forget.onclick = () => saveSetting("/settings/forget", {rule, list});
  item.append(make("span", null, rule), forget);
  return item;
}

function renderNotices(notices){
  setNotices.replaceChildren(...notices.map((text) => make("p", "set-notice", text)));
}

function renderRules(p){
  setAlways.replaceChildren(...p.always_here.map((rule) => ruleItem(rule, "allow")));
  if (!p.always_here.length) setAlways.append(make("li", "set-help", "Nothing saved yet."));
  setAskRules.replaceChildren(...p.ask_rules.map((rule) => ruleItem(rule, "ask")));
  setAskBlock.hidden = !p.ask_rules.length;
  setAuto.value = p.auto === null ? "" : String(p.auto);
}

async function loadTools(){
  const p = await getJSON("/settings?thread=" + encodeURIComponent(setThread));
  if (!p) return;
  renderNotices(p.notices);
  renderTools(p.tools);
  renderRules(p);
}

/* a change is saved for the chat the panel was opened for; the panel is then
   redrawn in place, keeping its scroll position and the control that was used */
async function saveSetting(url, body){
  const scroll = setTools.scrollTop, used = document.activeElement;
  const reason = await postJSON(url, {thread: setThread, ...body});
  if (reason) notice(reason, "bad");
  await loadTools();
  setTools.scrollTop = scroll;
  if (used?.type === "radio")
    [...setTools.querySelectorAll("input")].find((input) =>
      input.name === used.name && input.value === used.value)?.focus();
}

el("set-open").onclick = () => {
  el("policy").hidePopover();
  setThread = state.current;
  el("tools-title").textContent = "Tools and rules: " + threadTitle(setThread);
  loadTools();
  setPanel.showModal();
};
el("set-close").onclick = () => setPanel.close();
setFilter.oninput = applyFilter;
setAuto.onchange = () => saveSetting("/settings/auto",
  {auto: setAuto.value === "" ? null : setAuto.value === "true"});
