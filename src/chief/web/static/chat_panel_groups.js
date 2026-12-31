/* The chat panel's permission groups: a chip each, whose dot takes it away, a search to
   add one, what they come to together, and what they let other people here do. */
const picker = el("cp-picker"), pickerFind = el("cp-find-group");
let pickerAt = 0;  /* the group the arrows are on */

const chosenGroups = () => ownView().settings.groups.map((g) => g.name);
const powersOf = (page, name) => page.groups.find((g) => g.name === name);

function addGroup(name){
  closePicker();
  return saveSetting("groups", {add: name}, {where: "groups", group: name, yes: `Add ${name}`,
    said: `Added ${name}`, undo: () => removeGroup(name), from: "add", focus: "add"});
}
function removeGroup(name){
  const shown = groupRows(ownView()).map((g) => g.name), at = shown.indexOf(name);
  const next = shown.filter((n) => n !== name)[Math.min(at, shown.length - 2)];
  return saveSetting("groups", {remove: name}, {where: "groups", said: `Removed ${name}`,
    undo: () => addGroup(name), from: `remove ${name}`, focus: next ? `remove ${next}` : "add"});
}

/* the chat's groups as they show: ranked, then those that no longer exist */
function groupRows({settings, page}){
  const names = settings.groups.map((g) => g.name);
  const ranked = rankOf(page, names, settings.other_people);
  return [...ranked, ...names.filter((n) => !ranked.some((r) => r.name === n))
    .map((name) => ({name, gone: true}))];
}

function groupChip({name, color, adds, gone}, page, finished){
  const li = make("li", "cp-chip"), dot = dotOf({color});
  li.classList.toggle("gone", !!gone); li.classList.toggle("covered", !gone && !adds);
  li.dataset.color = color;
  li.dataset.words = gone ? "There is no group by this name now, so it adds nothing."
    : groupSentence(page, powersOf(page, name)) + (adds ? "" : " Adds nothing here.");
  const words = span("sr", li.dataset.words); words.id = `cp-says-${name}`;
  const title = span("cp-chip-name", name);
  title.onclick = () => tipOn(li);  /* a touch screen has no mouse to rest on it */
  if (finished) li.append(dot);
  else {
    const minus = linkButton("", () => removeGroup(name), "remove " + name, `Remove ${name}`);
    minus.className = "cp-minus"; minus.setAttribute("aria-describedby", words.id);
    minus.append(dot); li.append(minus);
  }
  li.append(title, words); return li;
}

const adding = () => panelWaits?.where === "groups" ? panelWaits.group : null;

function drawGroups(settings, page){
  const rows = groupRows({settings, page}), waits = adding();
  const chips = rows.map((row) => groupChip(row, page, settings.finished));
  if (waits){
    const li = make("li", "cp-chip waits"), group = powersOf(page, waits);
    li.dataset.color = group?.color ?? "";
    li.append(dotOf(group ?? {}), span("cp-chip-name", waits), span("sr", "waiting for your yes"));
    chips.push(li);
  }
  if (!settings.finished){
    const li = make("li"), add = make("button", "cp-add");
    add.id = "cp-add"; add.type = "button"; add.dataset.key = "add"; add.innerHTML = PLUS_ICON;
    add.setAttribute("aria-label", "Add a permission group"); add.title = "Add a permission group";
    add.setAttribute("aria-haspopup", "dialog");
    add.setAttribute("aria-expanded", String(!picker.hidden));
    if (!chips.length) add.append("Add a group");
    add.onclick = () => picker.hidden ? openPicker() : closePicker(true);
    li.append(add); chips.push(li);
  }
  setItems(el("cp-groups"), chips);
  setItems(el("cp-groups-ask"), askAt("groups"));
  const gone = rows.filter((r) => r.gone).map((r) => r.name);
  const idle = rows.filter((r) => !r.gone && !r.adds).map((r) => r.name);
  const adds = (names) => names.length > 1 ? "add" : "adds";
  setItems(el("cp-groups-notes"), [
    gone.length && `${listed(gone)} no longer ${gone.length > 1 ? "exist, so they add" : "exists, so it adds"} nothing.`,
    idle.length && `${listed(idle)} ${adds(idle)} nothing: this chat has all that ${idle.length > 1 ? "they give" : "it gives"} already.`,
    !rows.length && "No groups. A tool you set to On here still works.",
  ].filter(Boolean).map((words) => make("p", "cp-note", words)));
  const {can, count} = inTotal(page, settings);
  el("cp-total").textContent = can; el("cp-total-count").textContent = count;
  drawSteer(settings, page);
}

/* what other people here can steer, by what gives it: a group, or a tool that was set to
   On by itself and so stays when the groups go */
function drawSteer({steer}, page){
  el("cp-steer").hidden = !steer.length;
  setItems(el("cp-steers"), steer.map(({group, tool, words}) => {
    const li = make("li"), name = group ?? `${toolTitle(tool)}, set here`;
    const said = span("cp-steer-words", `${name}: ${listOf(words, 3)}`);
    said.title = words.join(", ");
    const remove = group
      ? linkButton("Remove", () => removeGroup(group), "steer " + group, `Remove ${group}`)
      : linkButton("Undo", () => setTools({[tool]: "default"}, {where: "groups",
        from: "steer " + tool, focus: "add"}), "steer " + tool,
      `Undo the change to ${toolTitle(tool)}`);
    li.append(dotOf(group ? powersOf(page, group) ?? {} : {}), said, remove); return li;
  }));
}

/* ---- the search for a group to add ---- */
/* the groups the chat could still get, that the search finds by name or by what they do */
function pickable(){
  const {page} = ownView(), has = chosenGroups(), text = pickerFind.value.trim().toLowerCase();
  return page.groups.filter((g) => !forSubagents(g) && !g.problem && !has.includes(g.name))
    .map((group) => ({group, says: groupSentence(page, group)}))
    .filter(({group, says}) => `${group.name} ${says}`.toLowerCase().includes(text));
}
function drawPicker(){
  const found = pickable(), list = el("cp-found");
  pickerAt = Math.min(pickerAt, Math.max(0, found.length - 1));
  list.replaceChildren(...found.map(({group, says}, at) => {
    const li = make("li"), words = make("small", null, says);
    li.id = `cp-found-${at}`; li.setAttribute("role", "option");
    li.setAttribute("aria-selected", String(at === pickerAt));
    words.title = says; li.append(dotOf(group), span(null, group.name), words);
    li.onclick = () => addGroup(group.name);
    li.onpointermove = () => { if (pickerAt !== at){ pickerAt = at; markFound(); } };
    return li;
  }));
  el("cp-found-none").hidden = !!found.length;
  el("cp-found-none").textContent = pickerFind.value.trim() ? "No group has that name."
    : "This chat has every group there is.";
  markFound();
}
function markFound(){
  const items = [...el("cp-found").children];
  items.forEach((li, at) => li.setAttribute("aria-selected", String(at === pickerAt)));
  if (!items.length) return pickerFind.removeAttribute("aria-activedescendant");
  pickerFind.setAttribute("aria-activedescendant", items[pickerAt].id);
  items[pickerAt].scrollIntoView({block: "nearest"});
}
function openPicker(){
  if (panelWaits){ panelWaits = null; drawPanel(); }
  pickerFind.value = ""; pickerAt = 0; picker.hidden = false;
  el("cp-add").setAttribute("aria-expanded", "true"); drawPicker(); pickerFind.focus();
}
/* `back` returns the focus to what opened it */
function closePicker(back){
  if (picker.hidden) return;
  picker.hidden = true; el("cp-add")?.setAttribute("aria-expanded", "false");
  if (back) el("cp-add")?.focus();
}
pickerFind.oninput = () => { pickerAt = 0; drawPicker(); };
pickerFind.onkeydown = (e) => {
  const found = el("cp-found").children, step = {ArrowDown: 1, ArrowUp: -1}[e.key];
  if (step && found.length){
    e.preventDefault(); pickerAt = (pickerAt + step + found.length) % found.length; markFound();
  } else if (e.key === "Enter"){ e.preventDefault(); found[pickerAt]?.click(); }
  else if (e.key === "Tab") closePicker(true);
};
document.addEventListener("pointerdown", (e) => {
  if (!e.target.closest?.("#cp-picker, #cp-add")) closePicker();
}, true);
