
/* a composer keydown -> "send" | "interrupt" | null (null: the textarea's own
   behaviour, so Shift+Enter inserts a newline and an IME keeps its Enter) */
function composerKey(e, touch){
  if (e.key !== "Enter" || e.isComposing) return null;
  if (e.ctrlKey || e.metaKey) return "interrupt";
  if (e.shiftKey || e.altKey) return null;
  return touch ? "interrupt" : "send";
}

/* would accepting `match` change the composer? A command typed in full is
   sent, not completed again, so "/model" + Enter runs /model */
function completes(value, match){
  return value.trim() !== match;
}
