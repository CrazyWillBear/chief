
/* The squad page's group chat: its posts, and the "#N" links to tasks, which task
   texts use too. */

function paintPosts(view, numbers){
  setItems(el("sp-posts"), view.posts.map((p) => postItem(p, numbers)));
  el("sp-older").hidden = !view.older;
}

/* a post, or a note on a task: who wrote it, how long ago, and its text */
function postItem(p, numbers){
  const li = make("li", "post"), body = make("div", "md");
  const age = agoAt(p.at, Date.now());
  li.append(make("p", "meta", `${p.author}, ${age === "now" ? "just now" : age + " ago"}`), body);
  setMarkdown(body, p.text); linkTasks(body, numbers);  /* markdown renders no raw HTML */
  return li;
}

/* a "#N" that names a task, as a button that opens it */
function taskLink(number){
  const b = make("button", "link task-ref", "#" + number); b.type = "button";
  b.onclick = () => openTaskRead(number); return b;
}

/* turns each "#N" naming a task into a link, in the text of a rendered node, but never
   inside a link, code or a block of code */
function linkTasks(node, numbers){
  const walk = document.createTreeWalker(node, NodeFilter.SHOW_TEXT), texts = [];
  for (let t = walk.nextNode(); t; t = walk.nextNode()) texts.push(t);
  for (const t of texts){
    if (t.parentElement.closest("a, code, pre")) continue;
    const pieces = taskRefs(t.data, numbers);
    if (pieces.some((p) => typeof p !== "string"))
      t.replaceWith(...pieces.map((p) => typeof p === "string" ? p : taskLink(p.number)));
  }
}
