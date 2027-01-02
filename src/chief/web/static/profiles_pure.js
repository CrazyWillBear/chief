/* What the Profiles section says, and when an open profile has changes. */
const PR_FIELDS = ["name", "model", "effort", "limit"];
const prFields = (p) => Object.fromEntries(PR_FIELDS.map((key) => [key, p[key]]));
const prDirty = (draft, before) => PR_FIELDS.some((key) => draft[key] !== before[key]);

/* the effort choices, with a level written by hand in the file after them */
const PR_EFFORTS = ["", "off", "low", "medium", "high", "xhigh", "max"];
const prEfforts = (level) => PR_EFFORTS.includes(level) ? PR_EFFORTS : [...PR_EFFORTS, level];

/* under the model: its window, never a guess put as fact */
function prHolds(model, view){
  if (view.window) return `Holds ${shortTokens(view.window)}.`;
  return view.assumed ? `Chief doesn\u2019t know how much ${model} holds, so it assumes `
    + `${shortTokens(view.assumed)}.` : "";
}
/* how full the bar is, in percent */
const prShare = (view) => Math.min(100, view.tokens / view.window * 100);
