/* The chat panel's second level: each tool On, Ask or Off for this chat, which groups
   give it, and a way back from what was changed here. "Ask" is "Ask me each time" to a
   screen reader. */
const setTools = el("set-tools"), setFilter = el("set-filter");
const SET_STATES = [["on", "On", "On"], ["ask", "Ask", "Ask me each time"],
  ["off", "Off", "Off"]];

const setTool = (name, state) => saveSetting("tool", {tools: {[name]: state}});

function toolStates(tool){
  if (tool.fixed)
    return span("set-fixed", SET_STATES.find(([value]) => value === tool.state)[1]);
  const states = make("div", "set-states");
  states.setAttribute("role", "radiogroup");
  states.setAttribute("aria-label", toolTitle(tool.name));
  for (const [value, short, full] of SET_STATES){
    const label = make("label", "set-state"), input = make("input");
    Object.assign(input, {type: "radio", name: "set-" + tool.name, value,
      checked: tool.state === value});
    input.setAttribute("aria-label", full);
    input.dataset.key = `${tool.name} ${value}`;
    if (!tool.editable) input.dataset.off = "";
    input.onchange = () => setTool(tool.name, value);
    label.append(input, span(null, short)); states.append(label);
  }
  return states;
}

function toolRow(tool){
  const row = make("div", "set-row"), words = make("div", "set-words");
  const {name, note, holder, groups, changed, editable} = tool, title = toolTitle(name);
  row.dataset.name = name;
  words.append(span("set-name", title));
  for (const line of [note, takenBy(holder), groups.length && `From ${listed(groups)}`])
    if (line) words.append(span("set-note", line));
  if (changed) words.append(changedHere("Changed here", editable
    && (() => setTool(name, "default")), "undo " + name, `Undo the change to ${title}`));
  row.append(words, toolStates(tool));
  return row;
}

function drawTools(tools){
  setItems(setTools, groupOrder(tools).map((group) => {
    const section = make("section", "set-group");
    section.append(make("h3", null, group === "Built in" || group === "MCP tools" ? group
      : serviceName(group)), ...tools.filter((tool) => tool.group === group).map(toolRow));
    return section;
  }));
  const changed = tools.filter((tool) => tool.changed).length;
  el("cp-changed").textContent = changed ? `${changed} changed here` : "None changed here";
  applyFilter();
}

function applyFilter(){
  for (const section of setTools.children){
    const rows = [...section.querySelectorAll(".set-row")];
    for (const row of rows) row.hidden = !matchesFilter(row.dataset.name, setFilter.value);
    section.hidden = rows.every((row) => row.hidden);
  }
  el("set-nothing").hidden = [...setTools.children].some((section) => !section.hidden);
}
setFilter.oninput = applyFilter;
