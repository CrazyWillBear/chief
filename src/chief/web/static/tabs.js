/* A row or column of tabs, as the ARIA tabs pattern has it. Each tab names its panel in
   aria-controls, and the chosen one has aria-selected. */

/* shows one tab's panel, hides the others' and marks the tab */
function openTab(shown){
  for (const tab of shown.parentElement.children){
    const on = tab === shown;
    tab.setAttribute("aria-selected", on); tab.tabIndex = on ? 0 : -1;
    el(tab.getAttribute("aria-controls")).hidden = !on;
  }
}

/* a click, the arrow keys, Home and End hand `show` the tab to open. Up and Down
   count only in a column: beside a row of tabs they scroll the page */
function wireTabs(list, show){
  list.onclick = (e) => {
    const tab = e.target.closest("[role=tab]");
    if (tab) show(tab);
  };
  list.onkeydown = (e) => {
    const tabs = [...list.children].filter((t) => !t.hidden);
    const at = tabs.findIndex((t) => t.getAttribute("aria-selected") === "true");
    const column = list.getAttribute("aria-orientation") === "vertical";
    const to = {ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: tabs.length - 1,
      ...(column && {ArrowDown: at + 1, ArrowUp: at - 1})}[e.key];
    if (to === undefined) return;
    e.preventDefault();
    const tab = tabs[(to + tabs.length) % tabs.length];
    show(tab); tab.focus();
  };
}
