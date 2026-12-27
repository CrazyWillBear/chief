/* Loaded in <head>, so the stored choice (else the system's) is set before the
   first paint and dark mode never flashes white. */
(() => {
  let stored = null;
  try { stored = localStorage.getItem("theme"); } catch { /* storage blocked */ }
  document.documentElement.dataset.theme = stored ||
    (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
})();
