
/* The hover effects of williamchastain.com. A .box fills with a circle that grows
   from the edge the cursor crossed and drains toward the edge it left by; a
   .magnet's circle and icon lean toward the cursor. The CSS draws both. */

/* where a ripple starts or ends for a cursor at (x, y) in a w*h box: just past
   the edge facing it. Inside, that is the nearest edge (the one it crossed);
   outside, the cursor clamped to OUT past the box. */
const OUT = 16;
function rippleOrigin(x, y, w, h){
  const clamp = (v, max) => Math.min(Math.max(v, -OUT), max + OUT);
  if (x < 0 || x > w || y < 0 || y > h) return {x: clamp(x, w), y: clamp(y, h)};
  const edge = Math.min(x, w - x, y, h - y);
  if (edge === x) return {x: -OUT, y};
  if (edge === w - x) return {x: w + OUT, y};
  return {x, y: edge === y ? -OUT : h + OUT};
}

if (typeof document !== "undefined"){
  /* chosen in Settings: nothing is aimed, so no circle grows from an edge or leans */
  const still = () => document.documentElement.dataset.motion === "reduced";
  const setAt = (node, x, y) => {
    if (still()) return;
    node.style.setProperty("--x", x + "px"); node.style.setProperty("--y", y + "px");
  };
  const aim = (e, node) => {
    const r = node.getBoundingClientRect();
    const o = rippleOrigin(e.clientX - r.left, e.clientY - r.top, r.width, r.height);
    setAt(node, o.x, o.y);
  };
  const crossed = (e) => {
    const box = e.target.closest?.(".box");
    if (box && !box.contains(e.relatedTarget)) aim(e, box);
    const magnet = e.target.closest?.(".magnet");
    if (magnet && e.type === "pointerout" && !magnet.contains(e.relatedTarget))
      setAt(magnet, 0, 0);
  };
  document.addEventListener("pointerover", crossed);
  document.addEventListener("pointerout", crossed);
  /* a click moves the selection: the chat being left drains toward the cursor */
  document.addEventListener("click", (e) => {
    if (e.detail && e.target.closest?.("#buflist"))
      document.querySelectorAll("#buflist .box").forEach((b) => aim(e, b));
  }, true);
  document.addEventListener("pointermove", (e) => {
    const magnet = e.pointerType !== "touch" && e.target.closest?.(".magnet");
    if (!magnet) return;
    const r = magnet.getBoundingClientRect(), pull = 0.35;
    setAt(magnet, (e.clientX - r.left - r.width / 2) * pull,
      (e.clientY - r.top - r.height / 2) * pull);
  });
}
