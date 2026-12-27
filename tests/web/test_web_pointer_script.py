"""Where the web client's hover ripple starts and ends (``pointer.js``), run under
node. Skipped without node."""

from typing import Any

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def origin(x: int, y: int) -> Any:
    """The ripple origin for a cursor at (x, y) in a 100 x 40 box."""
    expr = f"rippleOrigin({x}, {y}, 100, 40)"
    return run_js(read("pointer.js") + f"process.stdout.write(JSON.stringify({expr}));")


def test_a_ripple_starts_just_outside_the_edge_the_cursor_crossed() -> None:
    assert origin(2, 20) == {"x": -16, "y": 20}
    assert origin(98, 20) == {"x": 116, "y": 20}
    assert origin(50, 1) == {"x": 50, "y": -16}
    assert origin(50, 39) == {"x": 50, "y": 56}


def test_a_ripple_drains_toward_a_cursor_that_left() -> None:
    assert origin(50, 45) == {"x": 50, "y": 45}
    assert origin(400, -300) == {"x": 116, "y": -16}
