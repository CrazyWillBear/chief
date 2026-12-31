/* The chat panel's pure helpers: how a chat's permission groups rank, and what they and
   the chat's own changes add up to. `page` is the answer of /permission-groups, whose
   groups run from the most permissions to the fewest. Run under node with
   buffers_pure.js, tools_pure.js, settings_pure.js and permission_groups_pure.js. */

/* what a group gives a chat, as names two groups can be compared by: its tools, each
   service it takes whole that is not connected now, and each permission it widens */
function grantsOf(page, group){
  if (forSubagents(group)) return [];
  const away = group.allow.filter((entry) => entry.startsWith("server:")
    && !page.tools.some((t) => serverEntry(t.server) === entry));
  return [...page.tools.filter((t) => admitted(page, group, t)).map((t) => t.name),
    ...away, ...GIVES.filter((give) => gives(group.permissions, give))
      .map((give) => `the ${give.name} permission`)];
}

/* the chat's groups that are there, highest first, each with whether it adds something
   to the ones above it. `names` are the groups the chat has */
function rankOf(page, names){
  const given = new Set();
  return page.groups.filter((g) => names.includes(g.name)).map((group) => {
    const grants = grantsOf(page, group), adds = grants.some((g) => !given.has(g));
    grants.forEach((g) => given.add(g));
    return {name: group.name, color: group.color, adds};
  });
}

/* the header's mark: the top group, a dot for each other one that adds something, and
   how many more there was no room for. `top` is null for a chat with none */
const MARKS = 6;
function rankMarks(page, names){
  const [top = null, ...rest] = rankOf(page, names);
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

/* all a chat can do, in one sentence: its groups, and what was changed in the chat */
function inTotal(page, settings){
  const on = new Set(settings.tools.filter((t) => t.state !== "off").map((t) => t.name));
  const has = page.tools.filter((t) => on.has(t.name));
  if (!has.length) return "Can\u2019t use any tool.";  /* so no permission does anything */
  const permissions = Object.fromEntries(
    Object.entries(settings.permissions).map(([name, {now}]) => [name, now]));
  const names = settings.groups.map((g) => g.name);
  const whole = page.groups.some((g) => names.includes(g.name) && g.allow.includes("*"));
  const out = page.tools.filter((t) => !on.has(t.name)).map((t) => t.name);
  if (whole || !out.length)
    return groupSentence(page, {allow: ["*", ...on], deny: out, permissions});
  const full = [...new Set(has.map((t) => t.server))].filter((server) =>
    server !== null && toolsOf(page, server).every((t) => on.has(t.name)));
  return groupSentence(page, {allow: [...on, ...full.map(serverEntry)], deny: [],
    permissions});
}

/* where one of a chat's permissions comes from: {words, changed} */
const permissionFrom = ({set, from}) => set ? {changed: true, words: "Changed here"}
  : {changed: false, words: from.length ? `from ${listed(from)}` : "the default"};
