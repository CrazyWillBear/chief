
const proxySelect = el("proxy"), proxyRow = el("proxy-row");

async function loadProxy(tk){
  proxyRow.hidden = true;  /* until read: the last chat's choice isn't this one's */
  const p = await getJSON("/proxy?thread=" + encodeURIComponent(tk));
  if (!p || tk !== state.current) return;
  proxySelect.replaceChildren(new Option("This chat", ""),
    ...p.choices.map((key) => new Option(threadTitle(key), key)));
  proxySelect.value = p.proxy || "";
  proxyRow.hidden = !p.choices.length;  /* a member, say, can't have one */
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
