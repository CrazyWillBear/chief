/* The chat's tools-and-rules panel: each tool On, Ask me each time or Off; the
   always-here rules to forget; the ask rules that take arguments; auto mode. */
const setPanel = el("tools-panel"), setTools = el("set-tools"),
  setFilter = el("set-filter"), setAlways = el("set-always"),
  setAskBlock = el("set-ask-block"), setAskRules = el("set-ask-rules"),
  setAuto = el("set-auto");
const SET_STATES = [["on", "On"], ["ask", "Ask me each time"], ["off", "Off"]];

function toolRow(tool){
  const row = make("div", "set-row"), states = make("div", "set-states");
  row.dataset.name = tool.name;
  row.append(make("span", "set-name", tool.name), states);
  for (const [value, text] of SET_STATES){
    const label = make("label", "set-state"), input = make("input");
    input.type = "radio"; input.name = "set-" + tool.name; input.value = value;
    input.checked = tool.state === value;
    input.onchange = () => saveSetting("/settings/tool", {tool: tool.name, state: value});
    label.append(input, make("span", null, text));
    states.append(label);
  }
  return row;
}

function renderTools(tools){
  setTools.replaceChildren();
  for (const group of ["Built in", "MCP tools"]){
    const rows = tools.filter((tool) => toolGroup(tool.name) === group);
    if (!rows.length) continue;
    const section = make("section", "set-group");
    section.append(make("h3", null, group), ...rows.map(toolRow));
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

function ruleItem(rule){
  const item = make("li", "set-rule"), forget = make("button", "link", "×");
  forget.type = "button"; forget.title = `Forget ${rule}`;
  forget.setAttribute("aria-label", `Forget ${rule}`);
  forget.onclick = () => saveSetting("/settings/forget", {rule});
  item.append(make("span", null, rule), forget);
  return item;
}

function renderRules(p){
  setAlways.replaceChildren(...p.always_here.map(ruleItem));
  if (!p.always_here.length) setAlways.append(make("li", "set-help", "Nothing saved yet."));
  setAskRules.replaceChildren(...p.ask_rules.map((rule) => make("li", "set-rule", rule)));
  setAskBlock.hidden = !p.ask_rules.length;
  setAuto.value = p.auto === null ? "" : String(p.auto);
}

async function loadTools(){
  const tk = state.current;
  const p = await getJSON("/settings?thread=" + encodeURIComponent(tk));
  if (!p || tk !== state.current) return;
  renderTools(p.tools);
  renderRules(p);
}

/* a change is saved for the open chat, then the panel shows what was kept */
async function saveSetting(url, body){
  const reason = await postJSON(url, {thread: state.current, ...body});
  if (reason) notice(reason, "bad");
  loadTools();
}

el("set-open").onclick = () => {
  el("policy").hidePopover(); loadTools(); setPanel.showModal();
};
el("set-close").onclick = () => setPanel.close();
setFilter.oninput = applyFilter;
setAuto.onchange = () => saveSetting("/settings/auto",
  {auto: setAuto.value === "" ? null : setAuto.value === "true"});
