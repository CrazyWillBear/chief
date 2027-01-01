/* The message box while a squad is open: typing "@" in its group chat offers the squad's
   sessions and everyone, and a line under the box says who the message will wake. */

const nameOffers = () => state.group && pageView
  && mentionOffers(input.value.slice(0, input.selectionStart), pageView.members);
const namePop = completion(input, el("sp-names"), () => {
  const found = nameOffers();
  return {matches: found?.names ?? [], typed: found?.typed.length};
}, (name) => {
  const found = nameOffers();  /* the caret may have moved since they were shown */
  if (!found) return false;
  input.setRangeText(`@${name} `, found.at, input.selectionStart, "end");
  fitInput(); showWakes();
  return true;
});
input.addEventListener("input", showWakes);

/* empty for a plain chat, and until the squad is read: nobody is known yet */
function showWakes(){
  const shown = (m) => chatNames.get(m.thread) ?? m.name;
  el("sp-wakes").textContent = !state.page ? ""
    : !state.group ? `Goes to ${threadTitle(state.current)}, who leads ${state.page}. `
      + "Its members can\u2019t talk to each other, so there is no group chat."
    : pageView ? wakeHint(input.value, pageView.members, shown) : "";
}
