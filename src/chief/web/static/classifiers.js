/* The settings page's classifiers tab: who judges, and one row per classifier. The
   state comes from GET /classifiers and is drawn here. Names are prefixed cl, as the
   page shares one scope with the others. */
let clPage = null;          /* the state as the server last sent it */
const clOpen = new Set();   /* the rows whose details are open, kept across redraws */

async function loadClassifiers(){
  const page = await getJSON("/classifiers");
  if (!page) return notice("Couldn\u2019t load the classifiers. Open Settings again.", "bad");
  clPage = page;
  drawClassifiers();
}

function drawClassifiers(){
  if (!clPage) return;
  el("cl-notices").replaceChildren(...clPage.notices.map((t) => make("p", "set-notice", t)));
  drawWho();
  setItems(el("cl-list"), clPage.classifiers.map(clRow));
}

/* the judge and backup in config.yaml, whether a Jev key is in place, and the backup's
   use over the last week */
function drawWho(){
  const {judge, backup, models, keyed, week} = clPage;
  clModels(el("cl-judge"), models, judge);
  clModels(el("cl-backup"), models, backup);
  el("cl-key").textContent = `Jev key: ${keyed ? "in place" : "none"}`;
  el("cl-week").textContent = week.runs
    ? `In the last 7 days the backup answered ${week.backup} of ${week.runs} runs.`
    : "No classifier has run in the last 7 days.";
}

/* a select of the models, its blank choice first; a model no longer listed stays shown */
function clModels(select, models, value){
  const names = [...new Set(["", ...models, value])];
  select.replaceChildren(...names.map((name) => new Option(name || "Not set", name)));
  select.value = value;
}

/* one classifier: a details box whose summary says what it decides, what a yes does,
   its real name, where it came from, who last answered and its states */
function clRow(row){
  const li = make("li", "cl-row"), box = make("details", "cl-box");
  li.dataset.file = row.file; box.open = clOpen.has(row.file);
  box.ontoggle = () => (box.open ? clOpen.add(row.file) : clOpen.delete(row.file));
  const sum = make("summary", "cl-sum");
  sum.append(span("cl-title", row.title), span("meta", row.decides),
    span("meta", row.yes_does), make("code", "set-raw", row.name),
    span("meta", clOrigin(row.origin)), span("meta", clLast(row.last)),
    ...clBadges(row).map((text) => span("cl-badge", text)));
  box.append(sum);
  li.append(box); return li;
}

const clOrigin = (origin) => origin === "yours" ? "Yours"
  : origin === "chief" ? "From chief" : `From ${origin}`;

function clLast(last){
  if (!last) return "Not run in the last 7 days";
  if (last.model === null) return "Nothing answered";
  return `Answered by ${last.model}${last.backup ? " (the backup)" : ""}`;
}

function clBadges(row){
  return [
    row.problem && "Broken",
    row.by_hand && "Changed by hand",
    row.removed && "Package removed",
    row.added.length > 0 && "New check",
    row.update && "Update",
    row.last?.model === null && "Nothing answered",
  ].filter(Boolean);
}
