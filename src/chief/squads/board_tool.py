"""The ``squad_post`` native tool: a session's posts to its squad's board."""

from chief.provider.base import ToolSpec
from chief.squads.board import PAGE_POSTS, Board
from chief.squads.text import POST_CHARS, SquadError
from chief.tools import Tool, ToolContext, ToolRegistry

SQUAD_POST = "squad_post"

_SPEC = ToolSpec(
    name=SQUAD_POST,
    description=(
        "Post to your squad's message board, which every session in the squad "
        "reads. The leader is woken by every post. `@name` wakes that member; "
        "the others see the post when their next turn starts. `@all` wakes "
        "everyone and is for the leader only. Put an @ that names no one in "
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


def register_squad_post_tool(registry: ToolRegistry, board: Board) -> None:
    """Register the ``squad_post`` tool; the author is the calling session.

    Args:
        registry: Tool registry to add the tool to.
        board: Posts and reads back.
    """

    async def squad_post(
        context: ToolContext | None, text: str = "", before: str = ""
    ) -> str:
        if context is None:
            return "error: squad_post needs a session context"
        if text and before:
            return "error: give `text` to post or `before` to read, not both"
        try:
            if text:
                return await board.post(context.thread_key, text)
            return await board.page(context.thread_key, before or None)
        except SquadError as error:
            return f"error: {error}"

    registry.register(Tool(_SPEC, squad_post, wants_context=True))
