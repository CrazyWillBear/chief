/* The settings page's Accessibility section. chief keeps the choices and sends each page
   with them on its <html>; a change here sets them there at once. */
const axForm = el("ax-form");
let axSaving = Promise.resolve();  /* one request at a time, so the last choice stands */

/* each scheme's preview: the three marks, and a bar holding every part of the context */
for (const preview of axForm.querySelectorAll(".ax-preview")){
  const marks = make("span", "ax-marks"), bar = make("span", "parts-bar");
  marks.append(span("ax-bad", "\u26a0 Error"), span("ax-need", "? Warning"),
    span("ax-ok", "\u2713 Good"));
  for (const [key] of ROOM_PARTS){
    const part = make("i", "part");
    part.dataset.part = key;
    bar.append(part);
  }
  preview.append(marks, bar);
}

function axShow(choices){
  for (const [name, choice] of Object.entries(choices)){
    document.documentElement.dataset[name] = choice;
    axForm.elements[name].value = choice;
  }
}
async function axRead(){
  const choices = await getJSON("/accessibility");
  if (choices) axShow(choices);
  else notice("Couldn\u2019t load the accessibility settings. Open Settings again.", "bad");
}
function loadAccessibility(){ axSaving = axSaving.then(axRead); }

axForm.onchange = (e) => {
  const {name, value} = e.target;
  axSaving = axSaving.then(async () => {
    const reason = await postJSON("/accessibility", {[name]: value});
    if (!reason) return axShow({[name]: value});
    notice(`Not saved: ${reason}`, "bad");
    /* the radios go back to what the page is still drawn with */
    const {motion, colours} = document.documentElement.dataset;
    axShow({motion, colours});
  });
};
