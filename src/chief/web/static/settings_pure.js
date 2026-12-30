/* The tools-and-rules panel's pure helpers: how a tool is grouped and filtered. */
function toolGroup(name){
  return name.startsWith("mcp_") ? "MCP tools" : "Built in";
}

function matchesFilter(name, filter){
  return name.toLowerCase().includes(filter.trim().toLowerCase());
}
