"""Native tool: set up a chat with another person or group, or stop watching one."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from functools import partial

from chief.approvals import Approval
from chief.chats.card import CHAT_SETUP, called, chat_question, parts
from chief.chats.channel import ChatError
from chief.chats.setup import ChatPlan, ChatRequest, ChatSetup
from chief.gate_cards import AskApproval
from chief.hooks import HookRegistry, chat_card_lines, tell_chat_ready
from chief.permissions import Permissions
from chief.policy import Audience
from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry

logger = logging.getLogger(__name__)

Steerable = Callable[[list[str], Sequence[str], Permissions], Sequence[str]]

_SPEC = ToolSpec(
    name=CHAT_SETUP,
    description=(
        "Set up a chat with another person or group, when the owner asks you to "
        "text or engage them. start asks the owner once, on a card, then gives the "
        "chat its own session, a permission group, and a monitor that wakes that "
        "session on its messages; what is there already is kept. It sends nothing: "
        "brief the new session with send_msg. stop ends the watching and keeps the "
        "chat."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "stop"]},
            "who": {
                "type": "string",
                "description": (
                    "a contact's name, a phone number with its country code, an "
                    "email, or a group's name or id"
                ),
            },
            "name": {
                "type": "string",
                "description": "start: a person's name, if they are in no contact yet",
            },
            "tools": {
                "type": "string",
                "description": (
                    "start: the permission group the owner named, if any (default "
                    "texting); a group without reply can't answer the chat"
                ),
            },
            "squad": {
                "type": "string",
                "description": "start: a squad you lead that the chat should join",
            },
        },
        "required": ["action", "who"],
    },
)


class _ChatTool:
    """Asks the owner, sets the chat up, and tells the packages."""

    def __init__(
        self,
        setup: ChatSetup,
        ask: AskApproval,
        steerable: Steerable,
        hooks: HookRegistry,
        hooks_timeout: float,
        tell_owner: Callable[[str], Awaitable[None]],
    ) -> None:
        self._setup = setup
        self._ask = ask
        self._steerable = steerable
        self._hooks = hooks
        self._hooks_timeout = hooks_timeout
        self._tell_owner = tell_owner
        self._running: set[asyncio.Task[str]] = set()

    async def start(self, context: ToolContext, request: ChatRequest) -> str:
        """Ask the owner, then set the chat up."""
        plan = await self._setup.plan(request)
        target = plan.target
        notes = [
            *await self._setup.squad_notes(plan),
            *await chat_card_lines(
                self._hooks,
                self._hooks_timeout,
                logger,
                target.thread_key,
                target.name,
                target.is_group,
                None if plan.exists else request.caller,
            ),
        ]
        steers = self._steerable(list(plan.lists), plan.on, plan.permissions)
        question = partial(chat_question, plan, steers, notes)
        if await self._ask(context, question, "set up a chat") is Approval.DENY:
            return f"not set up: the owner did not approve a chat with {called(plan)}"
        # Stopping the turn must not leave half a chat, so this runs to its end.
        work = asyncio.create_task(self._finish(request, plan))
        self._running.add(work)  # the loop alone would not keep it alive
        work.add_done_callback(self._running.discard)
        return await asyncio.shield(work)

    async def _finish(self, request: ChatRequest, plan: ChatPlan) -> str:
        """Set an approved chat up and tell the packages; never raises ChatError."""
        try:
            await self._setup.carry_out(request, plan)
        except ChatError as error:
            return f"error: {error}"
        target = plan.target
        failed = await tell_chat_ready(
            self._hooks,
            self._hooks_timeout,
            logger,
            target.thread_key,
            target.name,
            target.is_group,
        )
        listed = parts(plan)
        if plan.watch and plan.watch.wake_thread != target.thread_key:
            # What it held is for the owner's card, not for the caller to read back.
            listed["monitor"] = f"#{plan.watch.id}, which now wakes this chat"
        done = "; ".join(f"{part}: {line}" for part, line in listed.items())
        said = f"ok: the chat with {called(plan)} is set up ({done})"
        if not failed:
            return said
        missing = f"missing is what these packages add to it: {', '.join(failed)}"
        await self._tell_owner(f"The chat with {called(plan)} is set up, but {missing}")
        return f"{said}, but {missing}. The owner was told."


def register_chat_tool(
    registry: ToolRegistry,
    setup: ChatSetup,
    *,
    ask: AskApproval,
    audience: Audience,
    steerable: Steerable,
    hooks: HookRegistry,
    hooks_timeout: float,
    tell_owner: Callable[[str], Awaitable[None]],
) -> None:
    """Register ``chat_setup``.

    Args:
        registry: Registry to add the tool to.
        setup: Sets the chats up.
        ask: The shared approval-card path.
        audience: Tells whether a thread's surface is the owner's.
        steerable: Says what permission groups, with a chat's own tools and
            permissions, let its people steer.
        hooks: The packages' ``chat_card`` and ``chat_ready`` hooks.
        hooks_timeout: Seconds each hook may take.
        tell_owner: Sends the owner a notice, when a package's part is missing.
    """
    tool = _ChatTool(setup, ask, steerable, hooks, hooks_timeout, tell_owner)

    async def chat_setup(
        action: str,
        who: str,
        name: str = "",
        tools: str = "",
        squad: str = "",
        context: ToolContext | None = None,
    ) -> str:
        if context is None or context.subagent is not None:
            return "error: chat_setup is for a session's own turn"
        if not audience(context.channel, context.thread_key):
            return "error: chat_setup works only in a chat that is the owner's alone"
        caller = context.thread_key
        try:
            if action == "start":
                request = ChatRequest(caller, who, name, tools, squad)
                return await tool.start(context, request)
            if action == "stop":
                return await setup.stop(caller, who)
        except ChatError as error:
            return f"error: {error}"
        return "error: action must be start or stop"

    registry.register(Tool(_SPEC, chat_setup, wants_context=True))
