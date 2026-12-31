/* The Permission groups page's pure helpers: what a group offers, what a tick or a
   service's choice changes in it, and its one-line sentence. `page` is the server's
   answer: {tools: [{name, server, powerful}], patterns: {entry: [names]}}. A group or
   a draft of one is {allow, deny}; no helper changes the one it is given. Run under
   node with buffers_pure.js, tools_pure.js and settings_pure.js. */
const serverEntry = (server) => "server:" + server;
const isService = (entry) => entry.startsWith("server:");
/* a group of every tool, but for what it leaves out */
const hasAll = (group) => group.allow.includes("*");
const hits = (page, entries, tool) => entries.some((entry) => entry === tool.name
  || (tool.server !== null && entry === serverEntry(tool.server))
  || !!page.patterns[entry]?.includes(tool.name));
/* the entries that can let a tool in: one of an opt_in service needs its own name, its
   service's entry or a pattern of that service (names_tool in chief/agent/tool_sets.py) */
const openers = (allow, tool) => !tool.opt_in ? allow : allow.filter((entry) =>
  entry === tool.name || entry === serverEntry(tool.server)
  || entry.split(/[*?[]/)[0].startsWith(`mcp_${tool.server}_`));
const letsIn = (page, allow, tool) => hits(page, openers(allow, tool), tool);
/* as group_admits in chief/tools/registry.py: a tool named in allow stays in when deny
   leaves out the rest of its service */
const admitted = (page, {allow, deny}, tool) => letsIn(page, allow, tool)
  && !hits(page, allow.includes(tool.name) ? deny.filter((e) => !isService(e)) : deny, tool);

/* an entry that leaves a tool out and that a tick can't take back, or null */
const keptOutBy = (page, group, tool) => group.deny.find((entry) =>
  entry !== tool.name && !isService(entry) && hits(page, [entry], tool)) ?? null;

/* ticks or unticks a tool. One that something else lets in is left out by name. In a
   group of every tool, unticking a service's tool also leaves out those it gets later */
function tick(page, group, tool, on){
  if (!on && tool.server !== null && hasAll(group)
      && serviceState(page, group, tool.server) === "all")
    group = setService(page, group, tool.server, "some");
  const draft = {allow: group.allow.filter((entry) => entry !== tool.name),
    deny: group.deny.filter((entry) => entry !== tool.name)};
  if (admitted(page, draft, tool) !== on) (on ? draft.allow : draft.deny).push(tool.name);
  return draft;
}

/* the services a group can use: the connected ones, then any it names besides */
function servicesOf(page, group){
  const named = [...group.allow, ...group.deny].filter(isService)
    .map((e) => e.slice("server:".length));
  const connected = page.tools.map((t) => t.server).filter((s) => s !== null).sort();
  return [...new Set([...connected, ...named])];
}
const toolsOf = (page, server) => page.tools.filter((t) => t.server === server);
const serviceName = (server) => server === "exa" ? "Web search" : capital(plainName(server));

/* "all" also covers the tools a service gets later, so it takes the service's entry */
function serviceState(page, group, server){
  const entry = serverEntry(server), tools = toolsOf(page, server);
  if (group.allow.includes(entry)) return "all";
  const some = tools.some((t) => admitted(page, group, t));
  if (hasAll(group) && !tools.some((t) => t.opt_in) && !group.deny.includes(entry) && (some || !tools.length)) return "all";
  return some ? "some" : "none";
}

/* whether tools a service gets later come in: its entry lets in all of them; `*`, or
   for an opt_in one a pattern of that service (`*` never does), may let in some */
function letsInLater(page, group, server){
  const entry = serverEntry(server);
  const wide = toolsOf(page, server).some((t) => t.opt_in)
    ? openers(group.allow, {server, opt_in: true}).some((e) => /[*?[]/.test(e))
    : hasAll(group);
  return !group.deny.includes(entry) && (wide || group.allow.includes(entry));
}

function setService(page, group, server, choice){
  const tools = toolsOf(page, server), entry = serverEntry(server);
  const own = [entry, ...tools.map((t) => t.name)];
  const clear = {allow: group.allow.filter((e) => !own.includes(e)),
    deny: group.deny.filter((e) => !own.includes(e))};
  const byItself = hasAll(group) && tools.length && !tools.some((t) => t.opt_in);
  if (choice === "all" && !byItself) clear.allow.push(entry);
  /* past what else lets it in, now or later */
  if (choice !== "all" && (hasAll(group) || tools.some((t) => letsIn(page, clear.allow, t))))
    clear.deny.push(entry);
  if (choice !== "some") return clear;
  return tools.reduce((draft, t) => tick(page, draft, t, admitted(page, group, t)), clear);
}

/* the entries no box here stands for: patterns, and tools that are not there now */
const handWritten = (page, group) => [["allow", "Lets in"], ["deny", "Leaves out"]]
  .flatMap(([key, words]) => group[key]
    .filter((e) => e !== "*" && !isService(e) && !page.tools.some((t) => t.name === e))
    .map((entry) => ({entry, words})));

/* who uses a group: new squad members if it is a default, loose chats, then each squad with its chats, then the squads that
   start new members on it, then subagents. Each is its pieces in a row: words, or a chat
   as {name, key} */
function usersOf(squads, group){
  const chat = (key) => ({name: threadTitle(key), key});
  const loose = group.chats.filter((tk) => !squadOf(squads, tk)).map((tk) => [chat(tk)]);
  const teams = squads.map((squad) => {
    const chats = group.chats.filter((tk) => squadOf(squads, tk) === squad);
    return chats.length
      ? [`squad ${squad.name} (`, ...withCommas(chats.map((tk) => [chat(tk)])), ")"] : [];
  });
  return [...(group.default ? [["new squad members, by default"]] : []), ...loose, ...teams.filter((t) => t.length),
    ...group.squads.map((name) => [`new members of squad ${name}`]),
    ...group.agents.map((a) => [`subagent ${a}`])];
}
const withCommas = (users) => users.flatMap((pieces, at) => at ? [", ", ...pieces] : pieces);

/* a question or refusal from the server. The lines after its first may each name a chat:
   its key, "Chat " and its key, or its key and ": words". Its name goes after the key, which stays: two chats
   can share a name, and this is about who gets access */
const withNames = (text) => text.split("\n").map((line, at) => {
  const end = line.lastIndexOf(": ");
  if (!at) return line;
  if (end < 0 && line.startsWith("Chat ")) return "Chat " + chatNamed(line.slice(5));
  return end < 0 ? chatNamed(line) : chatNamed(line.slice(0, end)) + line.slice(end);
}).join("\n");

const listed = (parts) => parts.length < 2 ? parts.join("")
  : `${parts.slice(0, -1).join(", ")}, and ${parts.at(-1)}`;
const SENTENCE_TOOLS = 4;  /* tools named before "N more tools" */
/* tools as words, the powerful ones first */
function toolWords(tools){
  const ranked = [...tools].sort((a, b) => b.powerful - a.powerful);
  const words = ranked.slice(0, SENTENCE_TOOLS).map(({name}) => {
    const title = toolTitle(name).replace("this chat", "the chat");
    return title.charAt(0).toLowerCase() + title.slice(1);
  });
  return [words, ranked.length - words.length];
}
const moreTools = (n) => `${n} more tool${n === 1 ? "" : "s"}`;

/* a group without an allow is for subagents, which get every tool it doesn't leave out
   and none of its permissions; one that holds nothing but permissions is for chats */
const onlyPermissions = (group) => !group.allow.length && !group.deny.length
  && Object.values(group.permissions ?? {}).some(Boolean);
const forSubagents = (group) => !group.allow.length && !onlyPermissions(group);

/* the permissions a group can give: the value that does, its switch's words, what the
   group's sentence says of it, and a note under the switch */
const GIVES = [
  {name: "chats", wide: "all", label: "Read all chats\u2019 messages",
    says: "Can read all chats\u2019 messages.", note: ""},
  {name: "internet", wide: "yes", label: "Use the internet from the terminal without asking",
    says: "Can use the internet from the terminal without asking.",
    note: "Also reaches other programs on this computer and your home network. "
      + "Scheduled commands stay offline."},
  {name: "files", wide: "any", label: "Reach any file", says: "Can reach any file.",
    note: "Your own chats do already, unless you changed that. With other people in the "
      + "chat, it can read every file chief can, other chats\u2019 settings included; each "
      + "change outside the chat\u2019s own folder still asks you."},
];
const gives = (permissions, {name, wide}) => permissions?.[name] === wide;
/* the permissions with one switched. Off puts back what `was` had, unless it gave it:
   what a group doesn't give takes nothing away */
const switched = (permissions, was, give, on) => ({...permissions,
  [give.name]: on ? give.wide : gives(was, give) ? null : was?.[give.name] ?? null});

const groupSentence = (page, group) => [toolSentence(page, group),
  ...forSubagents(group) ? []
    : GIVES.filter((give) => gives(group.permissions, give)).map((give) => give.says)].join(" ");

/* "Can reply in the chat, and use all of Web search." */
function toolSentence(page, group){
  if (onlyPermissions(group)) return "Gives permissions and no tools.";
  const subagents = forSubagents(group);
  if (subagents || group.allow.includes("*")){
    const all = {...group, allow: subagents ? ["*"] : group.allow};
    const [out, more] = toolWords(
      page.tools.filter((t) => t.server === null && hits(page, group.deny, t)));
    if (more) out.push(moreTools(more));
    const gone = servicesOf(page, group).flatMap((server) => {
      const tools = toolsOf(page, server);
      if (serviceState(page, all, server) === "none") return [serviceName(server)];
      return group.deny.includes(serverEntry(server))
        || !tools.every((t) => admitted(page, all, t)) ? [`some of ${serviceName(server)}`] : [];
    });
    const start = subagents ? "Only for subagents: can use every tool" : "Can use every tool";
    return start + (out.length ? `, but not ${listed(out)}.` : ".")
      + (gone.length ? ` Leaves out ${listed(gone)}.` : "");
  }
  const [does, more] = toolWords(
    page.tools.filter((t) => t.server === null && admitted(page, group, t)));
  const uses = more ? [moreTools(more)] : [];
  for (const server of servicesOf(page, group)){
    const choice = serviceState(page, group, server);
    if (choice === "none") continue;
    const whole = toolsOf(page, server).every((t) => admitted(page, group, t));
    const share = choice === "some" ? "some" : whole ? "all" : "most";
    uses.push(`${share} of ${serviceName(server)}`);
  }
  if (uses.length) does.push("use " + listed(uses));
  return does.length ? `Can ${listed(does)}.` : "Has no tool that is there now.";
}
