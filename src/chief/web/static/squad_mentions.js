
/* The squad page's message box: typing "@" offers the squad's sessions and everyone,
   and a line under the box says who the message will wake. */

/* hooks the offers and that line to the box. Enter picks an offer, and is a new line
   when none show */
function offerNames(box){
  const offers = () => pageView
    && mentionOffers(box.value.slice(0, box.selectionStart), pageView.members);
  const pop = completion(box, el("sp-names"), () => {
    const found = offers();
    return {matches: found?.names ?? [], typed: found?.typed.length};
  }, (name) => {
    const found = offers();  /* the caret may have moved since they were shown */
    if (!found) return false;
    box.setRangeText(`@${name} `, found.at, box.selectionStart, "end");
    showWakes();
    return true;
  });
  box.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing && pop.take()) e.preventDefault();
  });
  box.addEventListener("input", showWakes);
  /* a form's reset event comes before its fields change */
  box.form.addEventListener("reset", () => queueMicrotask(showWakes));
}

/* empty until the squad is read: nobody is known yet */
function showWakes(){
  el("sp-wakes").textContent = pageView
    ? wakeHint(el("sp-post").value, pageView.members, (m) => chatNames.get(m.thread) ?? m.name)
    : "";
}
