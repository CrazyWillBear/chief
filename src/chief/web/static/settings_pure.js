/* The chat panel's pure helpers for its tools: a tool's plain title, the order its
   groups show in, the filter, and who took a tool. Run under node with
   buffers_pure.js and tools_pure.js. */
/* a built-in tool's title, or an MCP tool's plain name: "mcp_google_list_events" ->
   "Google list events" */
const toolTitle = (name) => TOOL_TITLES[name] ?? capital(plainName(name));

/* Built in first, then each MCP server by name */
function groupOrder(tools){
  const groups = [...new Set(tools.map((tool) => tool.group))];
  return groups.sort((a, b) =>
    a === "Built in" ? -1 : b === "Built in" ? 1 : a.localeCompare(b));
}

/* the filter matches a tool's title or its raw name, in any case */
function matchesFilter(name, filter){
  const text = filter.trim().toLowerCase();
  return [name, toolTitle(name)].some((part) => part.toLowerCase().includes(text));
}

/* who took a tool, for an Off row that a session other than the owner took */
function takenBy(holder){
  return holder && holder !== "owner" ? `Taken by ${threadTitle(holder)}` : "";
}
