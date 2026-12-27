
/* tool -> [while it runs, once done, done several times] */
const TOOL_WORDS = {
  shell: ["Running a command", "ran a command", "ran % commands"],
  read_file: ["Reading a file", "read a file", "read % files"],
  write_file: ["Writing a file", "wrote a file", "wrote % files"],
  edit_file: ["Editing a file", "edited a file", "made % edits"],
  load_skill: ["Looking up how to do this", "loaded a skill", "loaded % skills"],
  spawn_agent: ["Starting a helper", "started a helper", "started % helpers"],
  send_msg: ["Messaging another chat", "messaged another chat",
    "sent % messages to other chats"],
  session: ["Looking through chats", "looked through chats", "looked through chats"],
  monitor: ["Checking monitors", "worked on monitors", "worked on monitors"],
  schedule: ["Checking the schedule", "worked on the schedule",
    "worked on the schedule"],
};

/* "mcp_google_list_events" -> "google list events" */
const plainName = (name) => name.replace(/^mcp_+/, "").replace(/_+/g, " ").trim();
const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

function liveLabel(name){
  return TOOL_WORDS[name]?.[0] ?? (/\s/.test(name) ? name : "Using " + plainName(name));
}
function doneLabel(name, times){
  const words = TOOL_WORDS[name];
  if (words) return times > 1 ? words[2].replace("%", times) : words[1];
  /* a name with spaces is a label chief wrote, like an approval's verdict */
  const base = /\s/.test(name) ? name : "used " + plainName(name);
  return times > 1 ? `${base} (${times} times)` : base;
}

/* a folded group's one line: what was done, in the order it was first done */
function groupLabel(tools){
  if (!tools.length) return "Thought it through";
  const times = new Map();
  tools.forEach((t) => times.set(t, (times.get(t) || 0) + 1));
  const parts = [...times].map(([name, n]) => doneLabel(name, n));
  const more = parts.length - 3;
  return capital(parts.slice(0, 3).join(", ")) + (more > 0 ? `, and ${more} more` : "");
}

/* the one argument that says what a call was about, on one line */
function callHint(args){
  const keys = ["command", "path", "file_path", "query", "url", "name", "description"];
  const key = keys.find((k) => typeof args[k] === "string" && args[k].trim());
  const text = key ? args[key] : Object.values(args).find((v) => typeof v === "string");
  return (text || "").replace(/\s+/g, " ").trim().slice(0, 200);
}

/* text shown for approval, with nothing in it able to hide or reorder what is
   there: characters that print as nothing or as odd blanks become their codes */
const plainly = (text) => text.replace(/(?![\n\t ])[\p{C}\p{Z}]/gu,
  (c) => `\\u{${c.codePointAt(0).toString(16)}}`);

/* a call's arguments -> [label, text] pairs; a lone command needs no label */
function argPairs(args){
  const pairs = Object.entries(args).map(([k, v]) =>
    [plainName(k), typeof v === "string" ? v : JSON.stringify(v, null, 2)]);
  if (pairs.length === 1 && pairs[0][0] === "command") pairs[0][0] = "";
  return pairs;
}

/* an approval card split for display. Every part of the question stays visible:
   `detail` is what is being approved, as the call's own arguments when the frame
   has them, else the question's words, and `note` whatever follows it once the
   typed answers ("yes 3 / no 3") are taken out. */
function cardParts({id, question, tool, args}){
  const mark = ` (#${id})? `, cut = question.lastIndexOf(mark);
  if (cut < 0)
    return {title: "Chief needs your OK", ref: `Request #${id}`, detail: [["", plainly(question)]],
      note: "", always: true};
  const head = question.slice(0, cut), tail = question.slice(cut + mark.length);
  const note = tail.split("\n").map((line) => line
    .replace(new RegExp(`(^| / )(yes|always|no) ${id}(?!\\d)`, "g"), " ")
    .replace(/\s+/g, " ").trim()).filter(Boolean).join("\n")
    .replace(/^\(saves (.*)\)$/, "\u201cAlways allow\u201d will cover $1.");
  const title = head.startsWith("approve network access") ? "Allow network access?"
    : !tool ? "Chief needs your OK"
    : tool === "shell" ? "Run this command?" : `Allow \u201c${plainName(tool)}\u201d?`;
  /* the plain title can read alike for two tools: `ref` has the exact name */
  const ref = `Request #${id}` + (tool ? `, ${tool}` : "");
  const detail = (args ? argPairs(args) : [["", capital(head.replace(/^approve /, ""))]])
    .map((pair) => pair.map(plainly));
  return {title, ref, detail, note: plainly(note),
    always: new RegExp(`(^|\\s)always ${id}(?!\\d)`).test(tail)};
}
