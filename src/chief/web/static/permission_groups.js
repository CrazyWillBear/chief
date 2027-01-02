/* The settings page, in place of the chat, with its side menu, and its permission
   groups section. Each group shows its color, one sentence and who uses it, with buttons to move, change
   and delete it. The editor holds a draft of one group; a refused save keeps it. */
const pgDialog = el("pg-dialog"), pgTools = el("pg-tools"), pgFilter = el("pg-filter"),
  pgName = el("pg-name"), pgDelete = el("pg-delete"), pgInstead = el("pg-instead");
let pgPage = null;      /* the groups as the server last sent them */
let pgWas = null;       /* the group being changed or deleted; null for a new one */
let pgDraft = {allow: [], deny: []};
let pgSome = new Set();  /* services set to Some that have no tool ticked yet */
let pgPlaceAsked = 0;   /* the newest question of where a new group goes */
const SERVICE_CHOICES = [["none", "None"], ["some", "Some"], ["all", "All"]];

/* a section is a tab of the menu, st-tab-<name>, and the panel it controls */
function showSection(tab){
  openTab(tab); el("st-body").scrollTop = 0;
  /* the other sections rename groups and profiles, which rewrites agent files, and
     each group names the agents that have it */
  if (tab.id === "st-tab-agents") loadAgents();
  if (tab.id === "st-tab-groups") loadGroups();
}
wireTabs(el("st-tabs"), showSection);

/* opens at `section`, or at the one open last */
function openSettings(section){
  closeDrawer(); closePanel();
  if (section) showSection(el("st-tab-" + section));
  if (!state.settings){
    closePage();
    state.settings = true;
    el("pane").classList.add("on-page"); el("settingspage").hidden = false;
    el("settings-open").setAttribute("aria-current", "page");
    renderHeader(); renderBuffers();
  }
  const profiles = loadProfiles(); loadAgents(); loadGroups(); loadClassifiers();
  loadPromptFiles(); loadAccessibility();
  return profiles;  /* showProfile waits for the table */
}
function closeSettings(){
  if (!state.settings) return true;
  if (!mayLeaveSettings()) return false;
  state.settings = false; pgDialog.close(); pgDelete.close(); agDialog.close();
  el("pane").classList.remove("on-page"); el("settingspage").hidden = true;
  el("settings-open").removeAttribute("aria-current");
  return true;
}
function settingsHeader(){
  el("title").textContent = "Settings"; el("title").title = "";
  el("model").textContent = "";
  document.title = "Settings \u2013 Chief";
}

/* ---- the list ---- */
async function loadGroups(){
  const page = await getJSON("/permission-groups");
  if (!page) return notice("Couldn\u2019t load the permission groups. Open Settings again.", "bad");
  pgPage = page;
  el("pg-notices").replaceChildren(...page.notices.map((t) => make("p", "set-notice", t)));
  drawGroups();
}
/* also when a chat's name changes, as each group names its chats */
function drawGroups(){
  if (pgPage) setItems(el("pg-list"), pgPage.groups.map(groupRow));
}

const swatch = (color) => {
  const dot = span("swatch"); dot.dataset.color = color; return dot;
};
/* a button that keeps the focus when the list is drawn again */
const groupButton = (button, act, name, label) => {
  button.type = "button"; button.dataset.key = `${act} ${name}`;
  button.setAttribute("aria-label", label); return button;
};

function groupRow(group, at){
  const li = make("li", "pg-group"), words = make("div", "pg-words"), {name} = group;
  words.append(make("h3", null, name), group.problem
    ? make("p", "set-notice", group.problem)
    : make("p", null, groupSentence(pgPage, group)), groupUsers(group));
  const acts = make("div", "pg-acts");
  for (const [way, by] of [["up", -1], ["down", 1]]){
    const move = groupButton(make("button", "magnet pg-" + way), way, name, `Move ${name} ${way}`);
    move.innerHTML = FOLD_ICON; move.disabled = !pgPage.groups[at + by];
    move.onclick = () => moveGroup(at, by); acts.append(move);
  }
  if (group.editable){
    const edit = groupButton(make("button", "link", "Change"), "change", name, `Change ${name}`);
    edit.onclick = () => editGroup(group); acts.append(edit);
  }
  if (group.problem || !group.shipped){
    const del = groupButton(make("button", "link", "Delete"), "delete", name, `Delete ${name}`);
    del.onclick = () => askDelete(group); acts.append(del);
  } else if (group.changed){
    const back = groupButton(make("button", "link", "Back to the original"), "original", name,
      `Put ${name} back to the original`);
    back.onclick = () => askDelete(group); acts.append(back);
  }
  li.dataset.name = name; li.append(swatch(group.color), words, acts); return li;
}

const USERS_SHOWN = 6;  /* more than this fold away under their count */
function groupUsers(group){
  const users = usersOf(state.squads, group);
  const words = withCommas(users).map((piece) => typeof piece === "string" ? piece
    : Object.assign(span(null, piece.name), {title: piece.key}));
  if (users.length <= USERS_SHOWN){
    const line = make("p", "meta", users.length ? "Used by " : "Not used");
    line.append(...words); return line;
  }
  const box = make("details", "meta");
  box.append(make("summary", "link", "Used by "
    + `${group.chats.length + group.squads.length + group.agents.length}`
    + " chats, squads and subagents"), make("p"));
  box.lastChild.append(...words); return box;
}

async function moveGroup(at, by){
  const names = pgPage.groups.map((g) => g.name), [name] = names.splice(at, 1);
  names.splice(at + by, 0, name);
  const reason = await postJSON("/permission-groups/order", {names});
  if (reason) notice(reason, "bad");
  await loadGroups();
  /* at an end the button used is off, so the other one takes the focus */
  const row = [...el("pg-list").children].find((li) => li.dataset.name === name);
  row?.querySelector(`.pg-${by < 0 ? "up" : "down"}:enabled, .pg-acts .magnet:enabled`)?.focus();
}

/* posts a change the server may first want agreed to. It answers with the question
   instead; the owner is asked it, and the change is sent again with the answer. The
   reason it did not happen, or null, and `words` when the owner says no. `title` makes
   the dialog's title from the question */
async function sendAgreed(url, body, title, action, words){
  let question = "";
  const reason = await postJSON(url, body, (t) => { question = t; });
  if (reason || !question) return reason && withNames(reason);
  if (!await ask(title(question), withNames(question), action)) return words;
  return sendAgreed(url, {...body, agreed: question}, title, action, words);
}
const sendGroup = (action, body) => sendAgreed("/permission-groups/" + action, body,
  (question) => question.startsWith("Other people")
    ? "Give other people more?" : "Give these chats the internet?",
  "Allow it", "Nothing was changed.");
function showProblem(id, reason){
  el(id).textContent = reason ?? ""; el(id).hidden = !reason;
}

/* ---- the editor ---- */
function editGroup(group){
  pgWas = group; pgSome = new Set();
  pgDraft = {allow: [...group?.allow ?? []], deny: [...group?.deny ?? []],
    permissions: {...group?.permissions}};
  el("pg-title").textContent = group ? `Change ${group.name}` : "New permission group";
  pgName.value = group?.name ?? ""; pgName.disabled = !!group?.shipped;
  el("pg-name-note").hidden = !group?.shipped;
  el("pg-colors").replaceChildren(make("legend", null, "Color"),
    choices("pg-color", pgPage.colors.map((c) => [c, capital(c)]), group?.color ?? pgPage.colors[0],
      () => {}, (color) => [swatch(color)]));
  pgFilter.value = ""; showProblem("pg-problem", null);
  drawEditor();
  pgDialog.showModal(); el("pg-body").scrollTop = 0;
}

/* a row of radio buttons; `mark` gives what goes before a choice's word */
function choices(name, options, chosen, onpick, mark = () => []){
  const row = make("div", "pg-choices");
  for (const [value, words] of options){
    const label = make("label", "set-state"), input = make("input");
    Object.assign(input, {type: "radio", name, value, checked: value === chosen});
    input.dataset.key = `${name} ${value}`;
    input.onchange = () => onpick(value);
    label.append(input, ...mark(value), span(null, words)); row.append(label);
  }
  return row;
}

/* draws the draft's tools again, keeping the place and the box that was used */
function drawEditor(){
  const body = el("pg-body"), scroll = body.scrollTop;
  const own = toolsOf(pgPage, null), hand = handWritten(pgPage, pgDraft);
  const sections = servicesOf(pgPage, pgDraft).map(serviceSection);
  sections.push(toolSection("Powerful tools",
    "These can change your computer, chief or other chats.", own.filter((t) => t.powerful)),
  toolSection("chief\u2019s other tools", "", own.filter((t) => !t.powerful)));
  if (hand.length && !pgFilter.value.trim()){
    const list = make("ul"); list.id = "pg-hand";
    list.append(...hand.map(({entry, words}) => {
      const li = make("li"); li.append(words + " ", make("code", "set-raw", entry)); return li;
    }));
    const box = section("Written by hand", "Kept as they are. Change them in config.yaml.");
    box.append(list); sections.push(box);
  }
  const forChats = pgDraft.allow.length > 0 || !pgWas || !forSubagents(pgWas);
  setItems(el("pg-gives"), forChats ? [permissionSection()] : []);
  const shown = sections.filter(Boolean);
  setItems(pgTools, shown); body.scrollTop = scroll;
  el("pg-nothing").hidden = !!shown.length;
  el("pg-subagents").hidden = forChats;
  el("pg-says").textContent = pgDraft.allow.length || GIVES.some((g) => gives(pgDraft.permissions, g))
    ? groupSentence(pgPage, {...pgDraft, deny: pgDraft.allow.length ? pgDraft.deny : []}) : "";
  sayPlace();
}
function redraft(draft){ pgDraft = {...pgDraft, ...draft}; drawEditor(); }

/* what the chats with the group may do, beside its tools. A group only gives, so each
   is a switch */
function permissionSection(){
  const box = section("Permissions",
    "A group only gives. To take a permission away, change it on the chat.");
  box.append(...GIVES.map((give) => {
    const row = make("div", "pg-gives"), label = make("label"), input = make("input", "switch");
    input.type = "checkbox"; input.dataset.key = "gives " + give.name;
    input.checked = gives(pgDraft.permissions, give);
    input.onchange = () => redraft({
      permissions: switched(pgDraft.permissions, pgWas?.permissions, give, input.checked)});
    label.append(span(null, give.label), input); row.append(label);
    if (give.note){
      const note = make("p", "meta", give.note); note.id = "pg-note-" + give.name;
      input.setAttribute("aria-describedby", note.id); row.append(note);
    }
    return row;
  }));
  return box;
}

function section(title, note){
  const box = make("fieldset"); box.append(make("legend", null, title));
  if (note) box.append(make("p", "meta", note));
  return box;
}
const found = (tools) => tools.filter((t) => matchesFilter(t.name, pgFilter.value));
/* null when the filter leaves none of its tools */
function toolSection(title, note, tools){
  const rows = found(tools).map(tickRow);
  if (!rows.length) return null;
  const box = section(title, note); box.append(...rows); return box;
}

/* a service: None, Some or All, and its tools unless it is None. Finding a tool shows
   it whatever the choice is, and a tick there makes it Some */
function serviceSection(server){
  const tools = toolsOf(pgPage, server), finding = !!pgFilter.value.trim();
  const rows = found(tools).map(tickRow);
  if (finding && !rows.length) return null;
  const now = serviceState(pgPage, pgDraft, server);
  const choice = now === "none" && pgSome.has(server) ? "some" : now;
  const box = section(serviceName(server), !tools.length ? "Not connected now."
    : tools.some((t) => t.opt_in) ? "Off by default: a chat has it only from a group that has it here."
    : "");
  box.append(choices("pg-service " + server, tools.length ? SERVICE_CHOICES
    : SERVICE_CHOICES.filter(([value]) => value !== "some"), choice, (value) => {
    pgSome.delete(server);
    if (value === "some") pgSome.add(server);
    redraft(setService(pgPage, pgDraft, server, value));
  }));
  if (choice === "all")
    box.append(make("p", "meta", "Also covers tools it gets later."
      + (tools.length ? " Untick one to leave it out"
        + (hasAll(pgDraft) ? ", and those it gets later with it." : ".") : "")));
  if (hasAll(pgDraft) && choice !== "all")
    box.append(make("p", "meta", letsInLater(pgPage, pgDraft, server)
      ? "Tools it gets later are let in. Pick All, then None, to leave those out too."
      : "Tools it gets later stay out until you tick them."));
  if (finding || choice !== "none") box.append(...rows);
  return box;
}

function tickRow(tool){
  const label = make("label", "pg-tool"), box = make("input"), words = span("set-words");
  const out = keptOutBy(pgPage, pgDraft, tool);
  box.type = "checkbox"; box.dataset.key = "tool " + tool.name;
  box.checked = admitted(pgPage, pgDraft, tool); box.disabled = !!out;
  box.onchange = () => {
    if (tool.server !== null) pgSome.add(tool.server);  /* the last untick stays on Some */
    redraft(tick(pgPage, pgDraft, tool, box.checked));
  };
  words.append(span("set-name", toolTitle(tool.name)), make("code", "set-raw", tool.name));
  if (out) words.append(span("set-note", `Left out by ${out}`));
  label.append(box, words); return label;
}

/* where the group goes once saved; editing never moves one, so only for a new one */
async function sayPlace(){
  const asked = ++pgPlaceAsked, line = el("pg-place");
  if (pgWas || !pgDraft.allow.length){ line.textContent = ""; return; }
  let above;
  await postJSON("/permission-groups/place", pgDraft, (t) => { ({above} = JSON.parse(t)); });
  if (asked !== pgPlaceAsked || above === undefined) return;
  line.textContent = above ? `Starts above ${above} in the list. You can move it later.`
    : "Starts at the bottom of the list. You can move it later.";
}

el("pg-form").onsubmit = async (e) => {
  e.preventDefault();
  const save = el("pg-save"), was = pgWas; save.disabled = true;
  const reason = await sendGroup("save", {...pgDraft, name: pgName.value, was: was?.name ?? "",
    before: was && {allow: was.allow, deny: was.deny, permissions: was.permissions},
    color: pgDialog.querySelector('[name="pg-color"]:checked').value});
  save.disabled = false;
  showProblem("pg-problem", reason);
  if (reason) return;
  const name = pgName.value.trim().replace(/\s+/g, " ");
  pgDialog.close(); await loadGroups();
  [...el("pg-list").children].find((li) => li.dataset.name === name)
    ?.scrollIntoView({block: "nearest"});
  notice(`Saved ${name}.`);
};

/* ---- deleting ---- */
function askDelete(group){
  pgWas = group;
  /* an entry over a group that comes with chief: that one is back once it goes */
  const stranded = group.shipped ? [] : group.stranded;
  el("pg-delete-title").textContent = group.changed
    ? `Put ${group.name} back to the original?` : `Delete ${group.name}?`;
  el("pg-delete-ok").textContent = group.changed ? "Put it back" : "Delete";
  el("pg-delete-body").textContent = group.changed
    ? `Your changes to it go, its color and permissions too, and the ${group.name} that `
      + "comes with chief is back. Chats that have it keep it."
    : group.shipped ? `The broken entry goes, and the ${group.name} that comes with chief is back.`
    : stranded.length ? `It is the only group of ${stranded.map(chatNamed).join(", ")}.`
    : "Chats and squads that have it keep their other groups.";
  el("pg-instead-row").hidden = pgInstead.disabled = !stranded.length;
  const others = pgPage.groups.filter((g) => g !== group && g.allow.length);
  pgInstead.replaceChildren(new Option("Choose a group", ""),
    ...others.map((g) => new Option(g.name, g.name)));
  showProblem("pg-delete-problem", null); pgDelete.showModal();
}
el("pg-delete-form").onsubmit = async (e) => {
  e.preventDefault();
  const {name, changed} = pgWas, button = el("pg-delete-ok"); button.disabled = true;
  const reason = await sendGroup("delete", {name, replacement: pgInstead.value});
  button.disabled = false;
  showProblem("pg-delete-problem", reason);
  if (reason) return;
  pgDelete.close(); notice(changed ? `${name} is back to the original.` : `Deleted ${name}.`); await loadGroups();
};

el("settings-open").onclick = () => openSettings();
el("pg-new").onclick = () => { if (pgPage) editGroup(null); };
el("pg-cancel").onclick = () => pgDialog.close();
el("pg-delete-cancel").onclick = () => pgDelete.close();
pgFilter.oninput = drawEditor;
