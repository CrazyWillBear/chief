
const proxySelect = el("proxy"), proxyRow = el("proxy-row");

/* reads a thread's proxy into a select and shows its row; `stillWanted` drops a read
   that has been overtaken. The default option is the one last filled or saved, so any
   other is a choice the owner has yet to save: a refill for the same thread keeps it.
   Returns whether the select was filled. Used by the policy panel and by the squad
   page. */
async function fillProxy(tk, select, row, stillWanted){
  row.hidden = true;  /* until read: the last chat's choice isn't this one's */
  const p = await getJSON("/proxy?thread=" + encodeURIComponent(tk));
  if (!p || !stillWanted()) return false;
  const [chosen] = select.selectedOptions, proxy = p.proxy || "";
  const unsaved = select.dataset.thread === tk && chosen && !chosen.defaultSelected;
  const option = (label, key) => new Option(label, key, key === proxy);
  select.replaceChildren(option("This chat", ""),
    ...p.choices.map((key) => option(threadTitle(key), key)));
  const keep = unsaved && p.choices.concat("").includes(chosen.value);
  select.value = keep ? chosen.value : proxy;  /* blank if it's no longer a choice */
  select.dataset.thread = tk;
  row.hidden = !p.choices.length;  /* a member, say, can't have one */
  return true;
}
function loadProxy(tk){
  return fillProxy(tk, proxySelect, proxyRow, () => tk === state.current);
}

el("policy").addEventListener("beforetoggle", (e) => {
  if (e.newState === "open") loadProxy(state.current);
});

let proxySaves = 0;
proxySelect.onchange = async () => {
  const tk = state.current, save = ++proxySaves;
  proxySelect.selectedOptions[0].defaultSelected = true;  /* being saved */
  const reason = await postJSON("/proxy", {thread: tk, proxy: proxySelect.value});
  if (reason) notice(`Settings not saved: ${reason}.`, "bad");
  /* a newer save reads for itself, and so does another chat's panel once opened */
  if (save === proxySaves && tk === state.current) loadProxy(tk);
};
