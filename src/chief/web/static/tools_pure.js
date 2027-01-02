
/* tool -> [while it runs, once done, done several times] */
const TOOL_WORDS = {
  shell: ["Running a command", "ran a command", "ran % commands"],
  read_file: ["Reading a file", "read a file", "read % files"],
  write_file: ["Writing a file", "wrote a file", "wrote % files"],
  edit_file: ["Editing a file", "edited a file", "made % edits"],
  load_skill: ["Looking up how to do this", "loaded a skill", "loaded % skills"],
  spawn_agent: ["Starting a subagent", "started a subagent", "started % subagents"],
  send_msg: ["Messaging another chat", "messaged another chat",
    "sent % messages to other chats"],
  session: ["Looking through chats", "looked through chats", "looked through chats"],
  monitor: ["Checking monitors", "worked on monitors", "worked on monitors"],
  schedule: ["Checking the schedule", "worked on the schedule",
    "worked on the schedule"],
};

/* a built-in tool's title in the tools panel: what it does, for the owner */
const TOOL_TITLES = {
  approval_result: "Check an approval",
  suggest_change: "Suggest a change",
  suggest_agent: "Suggest an agent",
  chat_setup: "Set up a chat",
  edit_file: "Edit files",
  finish: "Finish and report back",
  group_chat: "Post in group chats",
  load_skill: "Load a skill",
  monitor: "Run monitors",
  read_file: "Read files",
  reload: "Apply config changes",
  reply: "Reply in this chat",
  restart: "Restart chief",
  rollback: "Roll back a change",
  schedule: "Schedule tasks",
  send_msg: "Message another chat",
  session: "Manage chats",
  shell: "Run commands",
  spawn_agent: "Start a subagent",
  squad: "Manage squads",
  squad_task: "Report a squad task",
  switch_model: "Switch model",
  text_owner: "Text you",
  update: "Update chief",
  withdraw_approval: "Withdraw an approval",
  write_file: "Write files",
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

/* text shown for approval, with nothing in it able to hide what is there:
   characters that print as nothing or as odd blanks become their codes (the CSS
   keeps right-to-left letters from reordering the rest) */
const UNSEEN = /(?![\n\t ])[\p{C}\p{Z}\p{Default_Ignorable_Code_Point}\u2800]/gu;
const plainly = (text) => text.replace(UNSEEN,
  (c) => `\\u{${c.codePointAt(0).toString(16)}}`);

/* a lone command needs no label */
const unlabelled = (pairs) =>
  pairs.length === 1 && pairs[0][0] === "command" ? [["", pairs[0][1]]] : pairs;

/* a tool step's arguments -> [label, text] pairs */
const argPairs = (args) => unlabelled(Object.entries(args).map(([k, v]) =>
  [plainName(k), typeof v === "string" ? v : JSON.stringify(v, null, 2)]));

/* a card's buttons as [answer, label, class]; the always ones only when a rule
   can be saved, to the member's chat when the card is tagged with its name.
   A chat with other people never offers "everywhere" */
function cardAnswers(always, hereIn, hereOnly){
  const here = hereIn ? `Always in ${hereIn}` : "Always here";
  const answers = [["yes", "Allow", "box on"], ["always", here, "box"],
    ["always everywhere", "Always everywhere", "box"], ["no", "Don\u2019t allow", "box"]];
  return answers.filter(([a]) => !a.startsWith("always") ||
    (always && !(hereOnly && a === "always everywhere")));
}

/* a chat where the owner decides something: its key, then its sidebar name when that
   differs. A group's people choose its name, so the name loses every bracket and colon
   (but for the page's own "Group:" or "SMS:"), which could pass for the entry's end */
const ENDS = /[\p{Ps}\p{Pe}:\u02d0\u0589\u05c3\u2236\ua789\ufe13\ufe55\uff1a]/gu;
function chatNamed(tk){
  const title = threadTitle(tk), kind = /^(Group|SMS): /.exec(title)?.[0] ?? "";
  const name = title.slice(kind.length).replace(ENDS, " ").replace(/\s+/g, " ").trim();
  return title === tk || !name ? tk : `${tk} (${kind}${name})`;
}

/* an approval card split for display. The server sends the parts, with argument
   names exact; a card without them shows its whole question. */
function cardParts({id, question, tool, title, args, note, always, here_in,
  here_only, to}){
  if (!args)
    return {title: "Chief needs your OK", ref: `Request #${id}`,
      detail: [["", plainly(question)]], note: "", always: true};
  return {title: plainly(title), ref: `Request #${id}, ${plainly(tool)}`,
    detail: [...(to ? [["to chat", chatNamed(to)]] : []), ...unlabelled(args)]
      .map((pair) => pair.map(plainly)),
    note: plainly(note), always, hereIn: here_in && plainly(here_in),
    hereOnly: here_only};
}
