/* The settings page's Personality & instructions: Soul.md and the global Instructions.md,
   each in a box with its own draft and Save. */
const PROMPT_FILES = ["soul", "instructions"];
const pfDrafts = {};  /* what was typed and not saved, by file: chat_panel_pure.js */
let pfFiles = null;   /* each file's {text, problem}, as the server last sent them */

const pfUnsaved = () => PROMPT_FILES.some((name) => pfDrafts[name]);
function pfDrop(){
  for (const name of PROMPT_FILES){ pfDrafts[name] = null; pfDraw(name); }
}
window.addEventListener("beforeunload", (e) => { if (pfUnsaved()) e.preventDefault(); });

/* keeps what was typed; a box without changes shows what was just read */
async function loadPromptFiles(){
  const files = await getJSON("/prompt-files");
  if (!files) return notice(
    "Couldn\u2019t load Soul and the instructions. Open Settings again.", "bad");
  pfFiles = files;
  PROMPT_FILES.forEach(pfDraw);
}

function pfDraw(name){
  if (!pfFiles) return;  /* the boxes stay off until there is something to edit */
  const {text, problem} = pfFiles[name], draft = pfDrafts[name], box = el(`pf-${name}`);
  const shown = asTyped(draft?.text ?? text);
  if (box.value !== shown) box.value = shown;
  box.disabled = false;
  el(`pf-${name}-count`).textContent = instructionsCount(shown, draft);
  el(`pf-${name}-discard`).hidden = !draft;
  el(`pf-${name}-form`).querySelector("[type=submit]").disabled = !draft;
  showProblem(`pf-${name}-problem`,
    draft && draft.before !== text ? INSTRUCTIONS_CHANGED : problem);
}

for (const name of PROMPT_FILES){
  const box = el(`pf-${name}`);
  box.oninput = () => {
    pfDrafts[name] = draftOnType(pfDrafts[name], box.value, pfFiles[name].text);
    pfDraw(name);
  };
  el(`pf-${name}-discard`).onclick = () => {
    pfDrafts[name] = null; pfDraw(name); box.focus();
  };
  el(`pf-${name}-form`).onsubmit = async (e) => {
    e.preventDefault();
    const sent = pfDrafts[name];
    if (!sent) return;
    const reason = await postJSON("/prompt-files", {file: name, ...sent});
    if (reason) notice(`Not saved: ${reason}`, "bad");
    else {
      pfDrafts[name] = draftAfterSave(pfDrafts[name], sent);
      /* the file reads this now, whether or not the reload below gets through */
      pfFiles[name] = {text: sent.text.trim(), problem: null};
      pfDraw(name);
      notice("Saved");
    }
    await loadPromptFiles();
  };
}
