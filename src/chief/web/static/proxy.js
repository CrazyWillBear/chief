
const proxySelect = el("proxy"), proxyRow = el("proxy-row");

/* reads a thread's proxy into a select and shows its row; `stillWanted` drops a read
   that has been overtaken. Returns whether the select was filled. Used by the policy
   panel and by the squad page. */
async function fillProxy(tk, select, row, stillWanted){
  row.hidden = true;  /* until read: the last chat's choice isn't this one's */
  const p = await getJSON("/proxy?thread=" + encodeURIComponent(tk));
  if (!p || !stillWanted()) return false;
  select.replaceChildren(new Option("This chat", ""),
    ...p.choices.map((key) => new Option(threadTitle(key), key)));
  select.value = p.proxy || "";
  row.hidden = !p.choices.length;  /* a member, say, can't have one */
  return true;
}
function loadProxy(tk){
  return fillProxy(tk, proxySelect, proxyRow, () => tk === state.current);
}

el("policy").addEventListener("beforetoggle", (e) => {
  if (e.newState === "open") loadProxy(state.current);
});

proxySelect.onchange = async () => {
  const tk = state.current;
  const reason = await postJSON("/proxy", {thread: tk, proxy: proxySelect.value});
  if (reason) notice(`Settings not saved: ${reason}.`, "bad");
  loadProxy(tk);
};
