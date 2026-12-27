
/* the sidebar's order, top down: pinned chats lead, and each group keeps the
   order it came in. state.sessions stays newest first, so unpinning is exact */
const sidebarOrder = (sessions) =>
  [...sessions].sort((a, b) => !!b.pinned - !!a.pinned);

/* mirrors /delete: web scratch chats only, never the primary */
const deletable = (s) => s.channel === "web" && s.thread !== "web:main";

const GROUP_RE = /^[0-9a-f]{32}$/i;
const DRAFT = "web:(new chat)";  /* an unsent chat; named by its first message */

function threadTitle(tk){
  if (tk === "web:main") return "Main";
  if (tk === DRAFT) return "New chat";
  if (GROUP_RE.test(tk)) return "Group " + tk.slice(0, 4);
  return tk.startsWith("web:") ? tk.slice(4) : tk;
}

/* a new chat's thread key, from its first message; `taken` are existing keys.
   The server percent-encodes the key into a folder name (at most 255 bytes), so
   the cut counts encoded bytes, and whole characters: never half an emoji. */
const NAME_CHARS = 40, NAME_BYTES = 150;
function cutName(line){
  let name = "", chars = 0, bytes = 0;
  for (const c of line){
    chars++; bytes += /[a-z0-9]/.test(c) ? 1 : 3 * new Blob([c]).size;
    if (chars > NAME_CHARS || bytes > NAME_BYTES) return name.replace(/\s+\S*$/, "");
    name += c;
  }
  return name;
}
function chatKey(text, taken){
  const line = text.startsWith("/") ? "" : text.replace(/\s+/g, " ").trim();
  const name = cutName(line.toWellFormed()).replace(/[\s.,;:!?]+$/, "") || "Chat";
  const used = new Set(taken.map((t) => t.toLowerCase()));
  let key = "web:" + name;
  for (let n = 2; used.has(key.toLowerCase()); n++) key = `web:${name} ${n}`;
  return key;
}

/* the server's times are UTC, with or without an offset */
function ago(iso, now){
  if (!iso) return "";
  const at = Date.parse(/(Z|[+-]\d\d:\d\d)$/.test(iso) ? iso : iso + "Z");
  const min = Math.floor((now - at) / 60000);
  if (min < 1) return "now";
  if (min < 60) return min + "m";
  if (min < 1440) return Math.floor(min / 60) + "h";
  return Math.floor(min / 1440) + "d";
}

/* a reply preview for the sidebar: markdown marks and line breaks dropped */
function plainSnippet(text){
  return text
    .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/^\s{0,3}(#{1,6}|>|[-*+]|\d+[.)])\s+/gm, "")
    .replace(/[*_`~]/g, "")
    .replace(/\s+/g, " ").trim();
}
