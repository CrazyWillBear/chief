/* The chat panel's second level: each tool On, Ask or Off for this chat, which groups
   give it, and a way back from what was changed here. chief's own tools come first, then
   each service, which has a switch for all its tools. "Ask" is "Ask me each time" to a
   screen reader. */
const setFilter = el("set-filter"), toolList = el("set-tools");
const SET_STATES = [["on", "On", "On"], ["ask", "Ask", "Ask me each time"],
  ["off", "Off", "Off"]];
let toolSearch = "", onlyChanged = false;
const shutInSearch = new Set();  /* services folded while a search opened them */
const openServices = readOpen();  /* by name, in every chat, as this browser left them */
function readOpen(){
  try { return new Set(JSON.parse(localStorage.getItem("open services")) || []); }
  catch { return new Set(); }  /* storage blocked, or not ours */
}

const setTools = (tools, at) => saveSetting("tool", {tools}, at);
const searching = () => !!toolSearch.trim() || onlyChanged;
const shows = (tool) => (!onlyChanged || tool.changed) && findsTool(tool, toolSearch);

function toolRow(tool, page){
  const {name, note, holder, groups, changed, editable, fixed, state} = tool;
  const row = make("div", "cp-tool"), title = titleIn(tool), meta = make("p", "cp-meta");
  const where = "tool " + name;
  row.dataset.name = name; row.append(span("cp-tool-name", title));
  if (fixed){
    row.append(span("cp-fixed", "Always on")); meta.append(span(null, "It reports back"));
  } else {
    const states = choice(where, title, SET_STATES, state,
      (to, at) => setTools({[name]: to}, at));
    if (!editable) for (const input of states.querySelectorAll("input")) input.dataset.off = "";
    row.append(states);
    /* why it is off says more than that no group gives it */
    const none = state === "off" && note ? note
      : tool.packaged ? "A package gives it" : "No group gives it";
    meta.append(...fromGroups(page, groups, none));
    if (changed) meta.append(changedHere("Changed here", editable && (() =>
      setTools({[name]: "default"}, {where, from: `undo ${name}`, focus: `${where}=${tool.base}`})),
    "undo " + name, `Undo the change to ${title}`));
    if (note && state === "ask") meta.append(span(null, note));
    if (takenBy(holder)) meta.append(span(null, takenBy(holder)));
  }
  row.append(meta, ...askAt(where)); return row;
}

function countsLine(counts){
  return counts.map(([state, n]) => span(!n ? "zero" : state === "ask" ? "asks" : null,
    `${n} ${state}`));
}

function serviceRows(service, {tools, services_off: servicesOff}, page){
  const all = tools.filter((t) => t.group === service), rows = all.filter(shows);
  if (searching() && !rows.length) return null;
  const title = serviceName(service), where = "service " + service, key = "server:" + service;
  const open = searching() ? !shutInSearch.has(service) : openServices.has(service);
  const counts = stateCounts(all), touched = all.filter((t) => t.changed).length;
  const section = make("section", "cp-service"), head = make("div", "cp-service-head");
  const fold = make("button", "cp-fold cp-look"), heading = make("h4"), sum = make("p", "cp-meta");
  const body = make("div", "cp-service-tools");
  section.classList.toggle("expanded", open);
  body.id = `cp-in-${service}`; body.hidden = !open;
  fold.type = "button"; fold.dataset.key = "fold " + service;
  fold.innerHTML = FOLD_ICON; fold.append(span(null, title));
  fold.setAttribute("aria-expanded", String(open)); fold.setAttribute("aria-controls", body.id);
  fold.onclick = () => {
    const set = searching() ? shutInSearch : openServices;
    if (!set.delete(service)) set.add(service);
    if (set === openServices){
      try { localStorage.setItem("open services", JSON.stringify([...set])); }
      catch { /* storage blocked: it just won't be remembered */ }
    }
    drawPanel();
  };
  heading.append(fold); head.append(heading);
  /* a mixed service has nothing chosen. A search hides the switch, which would also set
     the tools it leaves out */
  const one = !all.length ? "off" : counts.find(([, n]) => n === all.length)?.[0] ?? null;
  if (!searching()){
    const states = choice(where, `All of ${title}`, SET_STATES, one,
      (to, at) => setTools({[key]: to}, at));
    if (all.length && !all.some((t) => t.editable))
      for (const input of states.querySelectorAll("input")) input.dataset.off = "";
    head.append(states);
  } else sum.append(span("cp-here", `${rows.length} of ${all.length} shown`));
  sum.append(...all.length ? countsLine(counts) : [span(null, "Not connected now")]);
  if (touched || service in servicesOff) sum.append(changedHere(
    touched ? `${touched} changed here` : "Changed here",
    () => setTools({[key]: "default"}, {where, from: `undo ${where}`, focus: "fold " + service}),
    `undo ${where}`, `Undo the changes to ${title}`));
  head.append(sum, ...askAt(where));
  if (open) body.append(...rows.map((tool) => toolRow(tool, page)));
  section.append(head, body); return section;
}

const changedTools = (settings) => settings.tools.filter((t) => t.changed).length;

/* the way into this level, and what it holds */
function drawEach(tools){
  const touched = tools.filter((t) => t.changed).length;
  el("cp-changed").textContent = [...stateCounts(tools).map(([state, n]) => `${n} ${state}`),
    ...touched ? [`${touched} changed here`] : []].join(" \u00b7 ");
}

function drawTools(settings, page){
  /* drawn afresh on the way in: out of sight, an old question could take the focus */
  if (panelLevel !== "tools") return el("cp-all-ask").replaceChildren(), toolList.replaceChildren();
  if (setFilter.value !== toolSearch) setFilter.value = toolSearch;
  const {tools, services_off: servicesOff} = settings;
  const own = ownSections(tools.filter(shows)).map(([heading, rows]) => {
    const section = make("section");
    section.append(make("h4", "cp-heading", heading), ...rows.map((t) => toolRow(t, page)));
    return section;
  });
  const services = servicesHere(tools, servicesOff);
  const sections = services.map((s) => serviceRows(s, settings, page)).filter(Boolean);
  const title = make("h3", null, "Connected services");
  title.id = "cp-services"; title.tabIndex = -1;
  setItems(toolList, [...own, ...sections.length ? [title, ...sections] : []]);
  drawChanged(settings, services.length);
  el("set-nothing").hidden = !!(own.length || sections.length);
  el("set-nothing").textContent = onlyChanged && !toolSearch.trim() ? "Nothing is changed here."
    : "No tool has that name.";
  panelBody.style.setProperty("--find", `${el("cp-find").offsetHeight}px`);
}

/* how much was changed here, with the ways to see and to undo it all */
function drawChanged(settings, services){
  const line = el("cp-changes"), n = changedTools(settings);
  const {tools, services_off: servicesOff} = settings, any = n || Object.keys(servicesOff).length;
  const items = [];
  if (any){
    const show = linkButton(onlyChanged ? "Show all" : "Show", () => {
      onlyChanged = !onlyChanged; shutInSearch.clear(); drawPanel();
    }, "only changed", onlyChanged ? "Show all tools" : "Show only the changed tools");
    show.classList.add("cp-look");
    const count = span(null); count.append(span("cp-mark"), `${n} changed here`);
    items.push(count, show, linkButton("Undo all", undoAll, "undo all",
      "Undo every change to the tools"));
  } else items.push(span(null, "Changes are for this chat only."));
  if (services && !searching()){
    const jump = linkButton(`${services} service${services > 1 ? "s" : ""} \u2193`, () => {
      el("cp-services").scrollIntoView(); el("cp-services").focus({preventScroll: true});
    }, "services");
    jump.classList.add("cp-look", "cp-jump"); items.push(jump);
  }
  setItems(line, items);
  function undoAll(){
    const was = picksNow(tools, servicesOff);
    const picks = Object.fromEntries([...Object.keys(servicesOff).map((s) => "server:" + s),
      ...tools.filter((t) => t.changed && t.editable).map((t) => t.name)].map((k) => [k, "default"]));
    onlyChanged = false;
    return setTools(picks, {where: "all", said: "Undone", from: "undo all", focus: "undo all",
      undo: () => setTools(was, {where: "all"})});
  }
  setItems(el("cp-all-ask"), askAt("all"));
}
setFilter.oninput = () => {
  toolSearch = setFilter.value; shutInSearch.clear(); panelWaits = null; drawPanel();
};
