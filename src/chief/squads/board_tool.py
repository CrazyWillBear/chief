"""The ``group_chat`` native tool: a session's posts to its squad's group chat."""

import json

from chief.adapters.base import OWNER
from chief.agent.reply_reminder import GROUP_CHAT, POSTED
from chief.hooks.pretool import CURRENT_TURN
from chief.provider.base import SENDER_KEY, ToolSpec
from chief.squads.board import PAGE_POSTS, Board
from chief.squads.text import POST_CHARS, SquadError
from chief.tools import Tool, ToolContext, ToolRegistry

# The most one turn can make, since the owner's last message in it if it had one: a
# model can post without end.
TURN_POSTS = 3

_SPEC = ToolSpec(
    name=GROUP_CHAT,
    description=(
        "Post to your squad's group chat, which every session in the squad and "
        "the owner read. Post only what the whole squad needs: send_msg reaches "
        "one session, and progress on a task goes in a note on it. No "
        "acknowledgements, and no reply that adds nothing. `@name` wakes that "
        "session and `@everyone` wakes all of them; a post that names no one "
        "wakes no one, and is read when each next turn starts. `@owner` wakes no "
        "one either: the owner reads every post. Put an @ that is no name in "
        f"`backticks`. At most {POST_CHARS:,} characters: put anything longer in "
        "a file in the squad's shared folder and post where it is. Without "
        f"`text` it reads the last {PAGE_POSTS} posts back; pass `before` for "
        "the ones before a post."
    ),
    parameters={
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "the post; omit it to read"},
            "before": {
                "type": "string",
                "description": "reading: a post id; the page ends just before it",
            },
        },
    },
)


def register_group_chat_tool(registry: ToolRegistry, board: Board) -> None:
    """Register the ``group_chat`` tool; the author is the calling session.

    Args:
        registry: Tool registry to add the tool to.
        board: Posts and reads back.
    """

    async def group_chat(
        context: ToolContext | None, text: str = "", before: str = ""
    ) -> str:
        if context is None:
            return "error: group_chat needs a session context"
        if text and before:
            return "error: give `text` to post or `before` to read, not both"
        try:
            if text:
                _check_turn(text)
                return await board.post(context.thread_key, text)
            return await board.page(context.thread_key, before or None)
        except SquadError as error:
            return f"error: {error}"

    registry.register(Tool(_SPEC, group_chat, wants_context=True))


def _check_turn(text: str) -> None:
    """Refuse a post the running turn may not make, before anything is stored."""
    posted = _posted_since_owner()
    if len(posted) >= TURN_POSTS:
        problem = f"{TURN_POSTS} posts is the most one turn can make"
    elif text.strip() in posted:
        problem = "you already posted that text in this turn"
    else:
        return
    raise SquadError(f"not posted, {problem}. End your turn now.")


def _posted_since_owner() -> list[str]:
    """Read the texts the running turn posted since the owner's last message in it."""
    turn = CURRENT_TURN.get()
    posted: list[str] = []
    calls = {}
    for message in turn.messages[turn.start :] if turn else []:
        # Only the owner's words start the count over: if another session's did, two
        # could keep each other posting.
        if message.get(SENDER_KEY) == OWNER:
            posted.clear()
        calls.update({c["id"]: c["function"] for c in message.get("tool_calls", ())})
        call = calls.get(message.get("tool_call_id"))
        if (
            call
            and call["name"] == GROUP_CHAT
            and str(message["content"]).startswith(POSTED)
        ):
            posted.append(json.loads(call["arguments"])["text"].strip())
    return posted
