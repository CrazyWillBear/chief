/* The settings page's Accessibility section. chief keeps the choices and sends each page
   with them on its <html>; a change here sets them there at once. */
const axForm = el("ax-form");
let axSaving = Promise.resolve();  /* one request at a time, so the last choice stands */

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
