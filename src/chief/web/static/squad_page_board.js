
/* The squad page's group chat: its posts, and the "#N" links to tasks, which task
   texts use too, the names it marks, and who is working on an answer. */

function paintPosts(view, numbers){
  setItems(el("sp-posts"), view.posts.map((p) => {
    const li = postItem(p, numbers); markNames(li, view.members);
    li.append(make("p", "answering")); return li;
  }));
  el("sp-older").hidden = !view.older; paintAnswering();
}

/* thread -> the newest post there was when its last turn ended.
   ponytail: kept by the page, which only sees the turns that end while it is open.
   Exact once /squads/page says when each woken session read a post (read_at) */
const turnEnds = {};
/* called with each status frame, before the status it replaces is gone */
function noteTurnEnd({thread, status}){
  const ran = thread in workingTimers || statusOf[thread]?.status === "working";
  const last = pageView?.posts.at(-1);
  if (ran && last && ["idle", "error", "stopped"].includes(status))
    turnEnds[thread] = last.id;
}

/* says under a post which of the sessions it woke are working on an answer */
function paintAnswering(){
  if (!pageView) return;
  const {posts, members} = pageView, owed = owedAnswers(posts, members, turnEnds);
  const working = members.filter((m) => statusOf[m.thread]?.status === "working");
  [...el("sp-posts").children].forEach((li, i) => {
    const names = working.filter((m) => owed.get(m.thread) === posts[i].id)
      .map((m) => m.name);
    const are = names.length > 1 ? "are" : "is";
    li.lastChild.textContent =
      names.length ? `${nameList(names)} ${are} working on an answer` : "";
  });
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
