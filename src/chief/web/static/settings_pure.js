/* The chat panel's pure helpers for its tools: a tool's plain title, the headings and
   services its tools show under, the search, and who took a tool. Run under node with
   buffers_pure.js and tools_pure.js. */
/* a built-in tool's title, or an MCP tool's plain name: "mcp_google_list_events" ->
   "Google list events" */
const toolTitle = (name) => TOOL_TITLES[name] ?? capital(plainName(name));

/* a tool's title among its own service's, which needn't say the service again:
   "List events" under Google */
function titleIn(tool){
  const start = `mcp_${tool.group}_`;
  return tool.name.startsWith(start) && tool.name.length > start.length
    ? capital(plainName(tool.name.slice(start.length))) : toolTitle(tool.name);
}

/* chief's own tools by what they are for; one that is in no list is chief's own business */
const OWN_HEADINGS = [
  ["Talking", ["reply", "send_msg", "text_owner", "group_chat"]],
  ["Chats and subagents", ["session", "chat_setup", "spawn_agent", "squad", "squad_task", "finish"]],
  ["This computer", ["shell", "read_file", "write_file", "edit_file"]],
  ["Timing", ["schedule", "monitor"]],
  ["chief itself", []]];

/* [heading, tools] for each heading that has any, in the order above, then what the chat
   names that no service has now */
function ownSections(tools){
  const mine = tools.filter((t) => t.group === "Built in");
  const known = OWN_HEADINGS.flatMap(([, names]) => names);
  const sections = OWN_HEADINGS.map(([heading, names]) => [heading, names.length
    ? names.flatMap((name) => mine.filter((t) => t.name === name))
    : mine.filter((t) => !known.includes(t.name))]);
  return [...sections, ["Not connected now", tools.filter((t) => t.group === "MCP tools")]]
    .filter(([, rows]) => rows.length);
}

/* the services with tools here or switched off here, by name */
const servicesHere = (tools, servicesOff) => [...new Set([
  ...tools.map((t) => t.group).filter((g) => g !== "Built in" && g !== "MCP tools"),
  ...Object.keys(servicesOff)])].sort((a, b) => a.localeCompare(b));

/* one of these texts holds the search, in any case */
const holds = (search, ...parts) =>
  parts.some((part) => part.toLowerCase().includes(search.trim().toLowerCase()));

/* the filter matches a tool's title or its raw name (the Permission groups page too) */
const matchesFilter = (name, filter) => holds(filter, name, toolTitle(name));

/* the panel's search finds a tool by its service too */
const findsTool = (tool, search) => matchesFilter(tool.name, search)
  || holds(search, titleIn(tool), tool.group === "Built in" ? "" : serviceName(tool.group));

/* how many tools are in each state: [state, count] from On to Off */
const stateCounts = (tools) => ["on", "ask", "off"].map((state) =>
  [state, tools.filter((t) => t.state === state).length]);

/* the picks that put back what the chat's changes are now, after an "Undo all". One name
   for a service that is off, then the tools that get past it */
function picksNow(tools, servicesOff){
  const off = Object.fromEntries(Object.keys(servicesOff).map((s) => [`server:${s}`, "off"]));
  const own = tools.filter((t) => t.editable
    && (t.group in servicesOff ? t.state !== "off" : t.changed));
  return {...off, ...Object.fromEntries(own.map((t) => [t.name, t.state]))};
}

/* who took a tool, for an Off row that a session other than the owner took */
function takenBy(holder){
  return holder && holder !== "owner" ? `Taken by ${threadTitle(holder)}` : "";
}
