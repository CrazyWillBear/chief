
/* The squad page's group chat: its posts, and the "#N" links to tasks, which task
   texts use too, the names it marks, and who is working on an answer. */

function paintPosts(view, numbers){
  setItems(el("sp-posts"), view.posts.map((p) => {
    const li = postItem(p, numbers); markNames(li, view.members);
    paintAnswering(li, p.answering); return li;
  }));
  el("sp-older").hidden = !view.older;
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
