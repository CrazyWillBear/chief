"""Read-only status routes for the statusbar: monitors, and the boot check.

``/posture`` is the web half of the boot check (#286) — automatic login is
documented to break silently after an OS update, so the owner must be able to
see chief's session state rather than notice its absence. An unsandboxed shell
(:mod:`chief.tools.shell.sandbox`) shows there too, for the same reason.
"""

import asyncio
import getpass
import os
import sys

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from chief.install.posture import read_posture
from chief.monitors.service import MonitorService


def build_status_routes(
    monitors: MonitorService,
    shell_problem: str | None = None,
) -> list[Route]:
    """Build the read-only ``/monitors`` and ``/posture`` routes.

    Args:
        monitors: Source of the monitor list.
        shell_problem: Why the shell is unsandboxed (None = sandboxed); leads
            the ``/posture`` line so it shows red like a login problem.

    Returns:
        The two status routes.
    """

    async def monitor_list(request: Request) -> Response:
        rows = await monitors.list_monitors()
        if not rows:
            return PlainTextResponse("none")
        return PlainTextResponse("; ".join(f"#{r.id} {r.description}" for r in rows))

    async def posture(request: Request) -> Response:
        platform = "darwin" if sys.platform == "darwin" else "linux"
        # getpass, not os.getlogin(): a daemon has no controlling terminal.
        # Off the loop: three subprocesses, one of them `fdesetup status`, and
        # the statusbar polls this every 10s per open tab.
        state = await asyncio.to_thread(
            read_posture, platform=platform, user=getpass.getuser(), uid=os.getuid()
        )
        problems = state.problems()
        if shell_problem is not None:
            problems = (f"shell NOT sandboxed: {shell_problem}", *problems)
        return PlainTextResponse("; ".join(problems) or "ok")

    return [
        Route("/monitors", monitor_list),
        Route("/posture", posture),
    ]
