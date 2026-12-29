
/* The squad page's message box: typing "@" offers the squad's sessions and everyone. */

/* hooks the offers to the box; Enter picks one, and is a new line when none show */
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
    return true;
  });
  box.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing && pop.take()) e.preventDefault();
  });
}
