/* The chat panel's pure helpers: how a chat's permission groups rank, and what they and
   the chat's own changes add up to. `page` is the answer of /permission-groups, whose
   groups run from the most permissions to the fewest. Run under node with
   buffers_pure.js, tools_pure.js, settings_pure.js and permission_groups_pure.js. */

/* what a group gives a chat, as names two groups can be compared by: its tools, each
   service it takes whole that is not connected now, and each permission it widens. An
   owner's own chat (`others` is false) reaches any file already */
function grantsOf(page, group, others){
  if (forSubagents(group)) return [];
  const away = group.allow.filter((entry) => entry.startsWith("server:")
    && !page.tools.some((t) => serverEntry(t.server) === entry));
  return [...page.tools.filter((t) => admitted(page, group, t)).map((t) => t.name),
    ...away, ...GIVES.filter((give) => gives(group.permissions, give)
      && (others || give.name !== "files"))
      .map((give) => `the ${give.name} permission`)];
}

/* the chat's groups that are there, highest first, each with whether it adds something
   to the ones above it. `names` are the groups the chat has */
function rankOf(page, names, others){
  const given = new Set();
  return page.groups.filter((g) => names.includes(g.name)).map((group) => {
    const grants = grantsOf(page, group, others), adds = grants.some((g) => !given.has(g));
    grants.forEach((g) => given.add(g));
    return {name: group.name, color: group.color, adds};
  });
}

/* the header's mark: the top group, a dot for each other one that adds something, and
   how many more there was no room for. `top` is null for a chat with none */
const MARKS = 6;
function rankMarks(page, names, others){
  const [top = null, ...rest] = rankOf(page, names, others);
  const adding = rest.filter((g) => g.adds);
  return {top, dots: adding.slice(0, MARKS - 1), more: Math.max(0, adding.length - MARKS + 1)};
}

/* the names a screen reader and the mark's tip say, highest first, gone ones last */
function rankWords(page, groups){
  const names = groups.map((g) => g.name), ranked = rankOf(page, names).map((g) => g.name);
  const gone = names.filter((n) => !ranked.includes(n)).map((n) => `${n} (no longer exists)`);
  const all = [...ranked, ...gone];
  if (!all.length) return "No permission group";
  return `Permission group${all.length > 1 ? "s" : ""}: ${all.join(", ")}`;
}

const listOf = (parts, most) => listed(parts.length > most
  ? [...parts.slice(0, most), `${parts.length - most} more`] : parts);

/* what a permission is for: without one of these it does nothing */
const FILE_TOOLS = ["read_file", "write_file", "edit_file"];
const NEEDS = {chats: ["shell"], internet: ["shell"], files: FILE_TOOLS};
const isOn = (settings, names) => settings.tools.some((t) =>
  names.includes(t.name) && t.state !== "off");

/* all a chat can do: {can: a sentence, count: how many tools that is}. It names three
   things and three services, and counts the rest */
function inTotal(page, settings){
  const on = settings.tools.filter((t) => t.state !== "off");
  const asks = on.filter((t) => t.state === "ask").length;
  const count = `${on.length} of ${settings.tools.length} tools`
    + (asks ? `, ${asks} ${asks > 1 ? "ask" : "asks"} first.` : ".");
  const {permissions, other_people: others} = settings;
  /* one that can't be set says nothing of what the chat may do */
  const now = Object.fromEntries(Object.entries(permissions)
    .map(([name, {now: value, unset}]) => [name, unset ? null : value]));
  const says = GIVES.filter((give) => gives(now, give) && isOn(settings, NEEDS[give.name])
    && (others || give.name !== "files")).map((give) => give.says);
  return {can: [canDo(page, settings.tools, on), ...says].join(" "), count};
}

const WORST = ["shell", "spawn_agent", "write_file", "edit_file"];
function canDo(page, tools, on){
  if (on.length === tools.length) return "can use every tool.";
  const powerful = page.tools.filter((t) => t.powerful).map((t) => t.name);
  /* the worst of them by name, then the other powerful ones, then the rest */
  const rank = (t) => WORST.includes(t.name) ? WORST.indexOf(t.name)
    : WORST.length + !powerful.includes(t.name);
  const own = on.filter((t) => t.group === "Built in" && !t.fixed)
    .sort((a, b) => rank(a) - rank(b)).map((t) => {
      const title = toolTitle(t.name);
      return title.charAt(0).toLowerCase() + title.slice(1);
    });
  const uses = servicesHere(tools, {}).flatMap((service) => {
    const all = tools.filter((t) => t.group === service);
    const n = all.filter((t) => t.state !== "off").length;
    return n ? [`${n === all.length ? "all" : n > all.length / 2 ? "most" : "some"} of `
      + serviceName(service)] : [];
  });
  const does = own.length > 3
    ? [...own.slice(0, 3), `do ${own.length - 3} more thing${own.length > 4 ? "s" : ""}`] : own;
  if (uses.length)
    does.push("use " + (uses.length > 3 ? `${uses.length} services` : listed(uses)));
  if (does.length) return `can ${listed(does)}.`;
  return on.length ? "has no tools but the ones it reports back with." : "has no tools.";
}

/* what "Own folder" means for the terminal */
function terminalNote(settings){
  if (!settings.other_people || settings.permissions.internet.unset)
    return "Commands in the terminal aren\u2019t held to this.";
  return "Of chief\u2019s own files, commands in the terminal see this chat\u2019s own "
    + "folder, its squad\u2019s shared folder and worktree, and what they need to run. "
    + "Other files on this computer stay open to them.";
}

/* ---- editing an Instructions.md or a Soul.md ----
   A draft is {text, before}: what is typed, and the file's text it was started from. */
const INSTRUCTIONS_MAX = 8000;
const asTyped = (text) => text.replace(/\r\n?/g, "\n");  /* a text box never holds a \r */

const INSTRUCTIONS_CHANGED =
  "The file changed after you started typing. Copy your text, then discard it to see the file.";

/* the draft once `typed` is in the box and the file reads `text`; null for none */
function draftOnType(draft, typed, text){
  const before = draft?.before ?? text;
  return typed === asTyped(before) && before === text ? null : {text: typed, before};
}

/* the draft once `sent` is saved: `now` may have been typed on while it was */
function draftAfterSave(now, sent){
  if (!now || now.text === sent.text) return null;
  return {...now, before: sent.text.trim()};
}

/* the line under a box, counted as the server saves it, without blank space at either
   end. A file already over the cap takes an edit no longer than it. */
function instructionsCount(shown, draft, unsaved = ". Not saved"){
  const size = [...shown.trim()].length;
  const most = Math.max(INSTRUCTIONS_MAX, [...asTyped(draft?.before ?? shown).trim()].length);
  return `${size} of ${INSTRUCTIONS_MAX}`
    + (size > most ? ", so it can\u2019t be saved" : draft ? unsaved : "");
}
