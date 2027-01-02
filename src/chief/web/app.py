"""The web UI's ASGI app: login, chat, sessions, SSE stream, monitor list."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route

from chief.adapters.base import HandleMessage, Inject, SendNow
from chief.agent.manager import SessionManager, VerifiedError
from chief.agent.squad_link import DeleteRefusedError
from chief.agent.wipe import UNGUARD_FIRST, ShieldedError
from chief.approvals import ApprovalBroker
from chief.commands import NOTHING_TO_STOP
from chief.home import chief_home, instance_id
from chief.hub import ObserverHub
from chief.mcpclient.oauth import OAuthBroker
from chief.monitors.service import MonitorService
from chief.persistence.chat_schedules import SchedulesChangedError
from chief.persistence.store import MessageStore
from chief.policy import StreamPolicy, guard_audience
from chief.session_status import SessionStatuses
from chief.web.accessibility import Accessibility
from chief.web.adapter import WebAdapter
from chief.web.assets import CHAT_PAGE, FONTS, LOGIN_PAGE, SCRIPT, STYLES, THEME_SCRIPT
from chief.web.auth import COOKIE_NAME, Auth
from chief.web.chat_names import ChatNames
from chief.web.composer import Composer
from chief.web.live import build_live_routes
from chief.web.oauth_routes import build_oauth_routes
from chief.web.policy_routes import build_policy_routes, readable_override
from chief.web.prompt_file_routes import build_prompt_file_routes
from chief.web.send_route import build_send_routes
from chief.web.squad_routes import shown_schedules
from chief.web.status_routes import build_status_routes
from chief.web.view import has_news, render_transcript, tool_call_response

_WRONG_PASSWORD = '<p class="err" role="alert">Wrong password. Try again.</p>'


def _whole(raw: str | None) -> int | None:
    """Read a query value as a whole number, or None when it is missing or not one."""
    # 18 digits always fit SQLite's 64-bit integer; a longer value is refused
    if raw is None or len(raw) > 18 or not raw.isdecimal():
        return None
    return int(raw)


def build_web_app(
    auth: Auth,
    adapter: WebAdapter,
    hub: ObserverHub,
    handle: HandleMessage,
    inject: Inject,
    send_now: SendNow,
    routable: Callable[[str], bool],
    monitors: MonitorService,
    store: MessageStore,
    palette: Callable[[], list[str]],
    manager: SessionManager,
    approvals: ApprovalBroker,
    channel_defaults: dict[str, StreamPolicy],
    owner_handles: tuple[str, ...],
    statuses: SessionStatuses,
    oauth: OAuthBroker | None = None,
    shell_problem: str | None = None,
    squad_routes: Sequence[Route] = (),
    settings_routes: Sequence[Route] = (),
    chat_names: ChatNames | None = None,
    composer: Composer | None = None,
    accessibility: Accessibility | None = None,
) -> Starlette:
    """Assemble the routes around the shared core services.

    Args:
        auth: Owner-password check and session cookie.
        adapter: The web channel adapter; names the default channel.
        statuses: Each chat's status and reason, for the sidebar's rows.
        hub: Fans frames out to watching browsers.
        handle: Runs a queued message as a turn.
        inject: Offers an interrupt-send to a thread's running turn
            (``Dispatcher.try_inject``).
        send_now: Moves a queued message into the running turn
            (``Dispatcher.send_now``).
        routable: Says whether a channel has an adapter to send on
            (``Dispatcher.routable``).
        monitors: Source of the sidebar monitor list.
        store: Backs the session list and per-thread transcript history.
        palette: Yields the current ``/command`` names for input completion.
        manager: Lists, pins, guards and deletes buffers for the sidebar.
        approvals: The broker the gate's cards run on; ``/approve`` resolves
            it directly, so a dashboard and an origin-channel answer race for
            the same pending future (#267).
        channel_defaults: The map ``Dispatcher`` resolves against, so
            ``/policy`` reports the provenance a turn will stream under (#265).
        owner_handles: The owner's handles, for the send-guard audience.
        oauth: Mounts the password-free ``/oauth/callback`` an MCP login ends
            on; omitted when there is no broker.
        shell_problem: Why the shell is unsandboxed (None = sandboxed); shown
            in the sidebar's boot check.
        squad_routes: The sidebar's squad routes, behind the owner login.
        settings_routes: The chat panel's and the settings page's routes,
            behind the login.
        chat_names: Names the iMessage rows of ``/sessions`` (a ``name`` field
            where it has one); omitted, the rows keep their ids.
        composer: Sends a watched chat's message box frames, and cancels its
            subagents; omitted, there are neither.
        accessibility: The owner's motion and colour settings, which the pages
            are drawn with; omitted, the defaults and no route to change them.

    Returns:
        The ASGI app.
    """

    def login_page(error: str) -> str:
        page = LOGIN_PAGE.replace("{error}", error)
        # Motion only: anyone who reaches the port sees this page, and the colour
        # choice would tell them about the owner's sight.
        return accessibility.mark(page, "motion") if accessibility else page

    async def index(request: Request) -> Response:
        if not auth.is_authed(request):
            return HTMLResponse(login_page(""))
        page = accessibility.mark(CHAT_PAGE) if accessibility else CHAT_PAGE
        return HTMLResponse(page)

    async def login(request: Request) -> Response:
        form = await request.form()
        if not auth.check_password(str(form.get("password", ""))):
            return HTMLResponse(login_page(_WRONG_PASSWORD), status_code=401)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            COOKIE_NAME, auth.cookie_value(), httponly=True, samesite="strict"
        )
        return response

    async def sessions(request: Request) -> Response:
        rows = await manager.list_sessions()
        errors = {str(r["thread"]): r.pop("error") for r in rows}
        now = await statuses.listing(errors)
        unseen = await store.unseen()
        for row in rows:
            row["status"], row["reason"] = now[str(row["thread"])]
            # ponytail: one stream_policy query per row; fine at LAN single-owner
            # scale (a handful of threads). Fold into list_sessions if it grows.
            thread, channel = str(row["thread"]), str(row["channel"])
            row["unread"] = has_news(unseen.get(thread, []))
            override = await readable_override(store, thread, channel, channel_defaults)
            row["send_guard"] = guard_audience(
                channel, thread, override, channel_defaults, owner_handles
            )
            row["verifiable"] = manager.verifiable(channel, thread)
            if name := manager.files.name(thread):
                row["name"] = name
        if chat_names is not None:
            imessage = [str(r["thread"]) for r in rows if r["channel"] == "imessage"]
            labels = await asyncio.to_thread(chat_names.names, imessage)
            for row in rows:
                if label := labels.get(str(row["thread"])):
                    row.setdefault("name", label)  # the owner's own name wins
        return JSONResponse(rows)

    async def history(request: Request) -> Response:
        thread = request.query_params.get("thread", "")
        if not thread:
            return JSONResponse([])
        shown = await store.shown(thread)
        return JSONResponse(render_transcript(shown.messages, shown.cursor))

    async def history_older(request: Request) -> Response:
        """One step of the folded rows above the page, and where the next starts."""
        thread = request.query_params.get("thread", "")
        before = _whole(request.query_params.get("before"))
        since_raw = request.query_params.get("since")
        since = _whole(since_raw)
        if before is None or (since_raw is not None and since is None):
            return PlainTextResponse(
                "before and since must be whole numbers", status_code=400
            )
        step = await store.shown_before(thread, before, since)
        return JSONResponse(
            {
                "rows": render_transcript(step.messages, step.cursor),
                "before": step.cursor,
            }
        )

    async def typing_refusal(thread: str) -> str | None:
        return await manager.squads.typing_refusal(thread)

    def busy(thread: str) -> bool:
        session = manager.peek(thread)
        return session is not None and session.busy

    def turn_id(thread: str) -> str | None:
        session = manager.peek(thread)
        return session.turn_id if session else None

    def announce_turn(thread: str) -> None:
        if running := turn_id(thread):
            frame = {"type": "turn", "thread": thread, "turn": running}
            hub.to_watchers(thread, frame)
        elif not busy(thread):
            # A forced compaction ends with no tick to say so.
            idle = {"type": "status", "thread": thread, "busy": False}
            hub.to_watchers(thread, idle)

    manager.set_on_busy(announce_turn)

    async def stop(request: Request) -> Response:
        """Stop the turn the page names; one that is over leaves the next alone."""
        body = await request.json()
        session = manager.peek(str(body.get("thread", "")))
        if session is None or not await session.stop_turn(str(body.get("turn", ""))):
            return PlainTextResponse(NOTHING_TO_STOP, status_code=409)
        return PlainTextResponse("", status_code=200)

    async def history_tool(request: Request) -> Response:
        """Return one tool call's args and result, fetched on a row click."""
        thread = request.query_params.get("thread", "")
        call_id = request.query_params.get("call_id", "")
        if not thread or not call_id:
            return JSONResponse({"status": "compacted"})
        running = busy(thread)
        messages = await store.call_messages(thread, call_id)
        return JSONResponse(tool_call_response(messages, call_id, running))

    async def delete(request: Request) -> Response:
        body = await request.json()
        thread = str(body.get("thread", ""))
        if not thread:
            return PlainTextResponse("no chat named", status_code=400)
        shown = shown_schedules(body)
        try:
            deleted = await manager.delete(
                thread,
                keep_commands=body.get("keep_commands") is True,
                shown=None if shown is None else shown.get(thread, []),
            )
        except (DeleteRefusedError, SchedulesChangedError) as refusal:
            return PlainTextResponse(str(refusal), status_code=409)
        except ShieldedError:
            return PlainTextResponse(UNGUARD_FIRST, status_code=409)
        if not deleted:
            return PlainTextResponse("chief is still working in it", status_code=409)
        return PlainTextResponse("", status_code=200)

    async def ending(request: Request) -> Response:
        """Name the schedules a delete of the chats in the query would end, by kind."""
        threads = request.query_params.getlist("thread")
        notes = await manager.schedule_notes(threads)
        return JSONResponse(notes._asdict())

    async def pin(request: Request) -> Response:
        body = await request.json()
        thread, pinned = str(body.get("thread", "")), body.get("pinned")
        if not isinstance(pinned, bool):
            return PlainTextResponse("pinned must be true or false", status_code=400)
        if not await manager.set_pinned(thread, pinned):
            return PlainTextResponse("that chat isn't saved yet", status_code=404)
        # Every open page, not only those watching the thread: it is the sidebar.
        hub.broadcast({"type": "pin", "thread": thread, "pinned": pinned})
        return PlainTextResponse("", status_code=200)

    def flag(
        name: str, setter: Callable[[str, bool], Awaitable[bool]]
    ) -> Callable[[Request], Awaitable[Response]]:
        """A route setting one owner's flag on a chat, refusals as text."""

        async def route(request: Request) -> Response:
            body = await request.json()
            thread, value = str(body.get("thread", "")), body.get(name)
            if not isinstance(value, bool):
                return PlainTextResponse(f"{name} must be true or false", 400)
            try:
                if not await setter(thread, value):
                    return PlainTextResponse("that chat isn't saved yet", 404)
            except VerifiedError as refusal:
                return PlainTextResponse(str(refusal), status_code=409)
            return PlainTextResponse("", status_code=200)

        return route

    async def commands(request: Request) -> Response:
        return JSONResponse(palette())

    async def app_css(request: Request) -> Response:
        return Response(STYLES, media_type="text/css")

    async def app_js(request: Request) -> Response:
        return Response(SCRIPT, media_type="application/javascript")

    async def theme_js(request: Request) -> Response:
        return Response(THEME_SCRIPT, media_type="application/javascript")

    async def instance(request: Request) -> Response:
        # Read by `chief status` and the installer: is it their chief that answers?
        return PlainTextResponse(instance_id(chief_home()))

    async def font(request: Request) -> Response:
        return Response(
            FONTS[request.url.path.removeprefix("/")],
            media_type="font/woff2",
            headers={"cache-control": "max-age=604800"},
        )

    return Starlette(
        routes=[
            Route("/", index),
            Route("/login", login, methods=["POST"]),
            Route("/instance", instance),
            *auth.guard(
                [
                    *build_send_routes(
                        store,
                        adapter.name,
                        handle,
                        inject,
                        send_now,
                        routable,
                        typing_refusal,
                    ),
                    Route("/sessions", sessions),
                    Route("/stop", stop, methods=["POST"]),
                    Route("/delete", delete, methods=["POST"]),
                    Route("/delete", ending, methods=["GET"]),
                    Route("/pin", pin, methods=["POST"]),
                    Route(
                        "/shield",
                        flag("shielded", manager.set_shielded),
                        methods=["POST"],
                    ),
                    Route(
                        "/verify",
                        flag("verified", manager.set_verified),
                        methods=["POST"],
                    ),
                    Route("/history", history),
                    Route("/history/older", history_older),
                    Route("/history/tool", history_tool),
                    Route("/commands", commands),
                    *build_live_routes(
                        hub,
                        approvals,
                        busy,
                        turn_id,
                        store,
                        composer.opened if composer else None,
                    ),
                    *(composer.routes() if composer else []),
                    *build_policy_routes(store, channel_defaults, adapter.name),
                    *build_status_routes(monitors, shell_problem),
                    *(accessibility.routes() if accessibility else []),
                    *build_prompt_file_routes(manager.setup.end),
                    *squad_routes,
                    *settings_routes,
                ]
            ),
            *(build_oauth_routes(oauth) if oauth is not None else []),
            Route("/app.css", app_css),
            Route("/app.js", app_js),
            Route("/theme.js", theme_js),
            *(Route(f"/{name}", font) for name in FONTS),
        ]
    )
