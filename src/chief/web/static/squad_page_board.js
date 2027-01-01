/* The open squad's group chat, in the middle of the page as a chat is: its posts, the
   owner's own, how far they are read, and the "#N" links to tasks, which task texts use
   too, the names it marks, and who is working on an answer. */
const groupBox = el("squadpage");
let groupPinned = true;  /* at the bottom, so a new post is followed */
let postSeen = null;     /* the newest post the server was told is read */

groupBox.addEventListener("scroll", () => {
  groupPinned = nearBottom(groupBox); if (groupPinned) el("sp-jump").hidden = true;
  /* a full step on screen: with less, the last one asked for is still to come */
  if (groupBox.scrollTop < TOP_MARGIN && pageView?.older
    && pageView.posts.length === pagePosts) showOlder();
});
function groupToBottom(){
  groupPinned = true; groupBox.scrollTop = groupBox.scrollHeight; el("sp-jump").hidden = true;
}
el("sp-jump").onclick = groupToBottom;

/* the post in view keeps its place, whatever comes in above or below it */
function paintPosts(view, numbers){
  const list = el("sp-posts"), newest = list.lastElementChild?.dataset.post;
  const top = groupBox.getBoundingClientRect().top;
  const anchor = [...list.children].find((li) => li.getBoundingClientRect().bottom > top);
  const at = anchor?.getBoundingClientRect().top;
  setItems(list, view.posts.map((p) => {
    const li = postItem(p, numbers); markNames(li, view.members);
    li.classList.add("msg", p.owner ? "owner" : "chief"); li.dataset.post = p.id;
    paintAnswering(li, p.answering); return li;
  }));
  el("sp-older").hidden = !view.older; el("sp-none").hidden = !!view.posts.length;
  if (groupPinned) return;  /* paintPage goes to the bottom */
  const same = [...list.children].find((li) => li.dataset.post === anchor?.dataset.post);
  if (same) groupBox.scrollTop += same.getBoundingClientRect().top - at;
  if (view.posts.at(-1)?.id !== newest) el("sp-jump").hidden = false;
}

/* the group chat is in view: in a visible tab, and with no panel over it */
const groupOnScreen = () => state.group && !document.hidden
  && !(phone.matches && !panel.hidden);
/* the owner has seen the posts painted so far: the server keeps the mark. One that has
   come in since is not painted, so it stays unread */
async function seePosts(){
  const newest = pageView?.posts.at(-1)?.id;
  if (!newest || newest === postSeen || !groupOnScreen()) return;
  postSeen = newest;
  const reason = await postJSON("/squads/read", {squad: state.page, post: newest});
  if (reason && postSeen === newest) postSeen = null;  /* told again at the next chance */
}
document.addEventListener("visibilitychange", seePosts);

/* posts what the box holds. A refusal puts it back, before what was typed since */
async function postToGroup(){
  const text = input.value.trim(), owner = boxFor;
  if (!text) return;
  setBoxText(owner, ""); groupToBottom();
  const reason = await postJSON("/squads/post", {squad: state.page, text}, notice);
  if (!reason) return;
  notice(`Not sent: ${reason}`, "bad");
  setBoxText(owner, [text, boxText(owner)].filter(Boolean).join("\n"));
}

/* says under a post which of the sessions it woke are working on an answer */
function paintAnswering(li, names){
  const shown = names.map(shownAs), are = shown.length > 1 ? "are" : "is";
  li.append(make("p", "answering",
    shown.length ? `${nameList(shown)} ${are} working on an answer` : ""));
}

/* when a post or a direct send was made, as the posts say it: "just now" or "X ago" */
function agoText(at){
  const age = agoAt(at, Date.now());
  return age === "now" ? "just now" : `${age} ago`;
}

/* a post, or a note on a task: who wrote it, how long ago, and its text. The owner is
   told by the flag, as a session may be called "the owner" too */
function postItem(p, numbers){
  const li = make("li", "post"), body = make("div", "md");
  const author = p.owner ? "You" : shownAs(p.author);
  li.append(make("p", "meta", `${author}, ${agoText(p.at)}`), body);
  setMarkdown(body, p.text); linkTasks(body, numbers);  /* markdown renders no raw HTML */
  return li;
}

/* a "#N" that names a task, as a button that opens it */
function taskLink(number){
  const b = make("button", "link task-ref", "#" + number); b.type = "button";
  b.onclick = () => openTaskRead(number); return b;
}

/* turns each "#N" naming a task into a link, in the text of a rendered node */
const linkTasks = (node, numbers) => rewriteText(node,
  (text) => taskRefs(text, numbers), (p) => taskLink(p.number));

/* makes each "@name" that names a squad's session, or all of them, stand out */
const markNames = (node, members) => rewriteText(node,
  (text) => mentionRefs(text, members),
  (p) => p.threads ? span("mention", p.text) : p.text);

/* redraws the pieces `split` finds in a rendered node's text, but never inside a link,
   code or a block of code */
function rewriteText(node, split, draw){
  const walk = document.createTreeWalker(node, NodeFilter.SHOW_TEXT), texts = [];
  for (let t = walk.nextNode(); t; t = walk.nextNode()) texts.push(t);
  for (const t of texts){
    if (t.parentElement.closest("a, code, pre")) continue;
    const pieces = split(t.data);
    if (pieces.some((p) => typeof p !== "string"))
      t.replaceWith(...pieces.map((p) => typeof p === "string" ? p : draw(p)));
  }
}
