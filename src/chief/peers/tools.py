"""The ``send_msg`` native tool.

A dedicated tool rather than a ``session action=send`` verb: a deliberate
departure from DESIGN.md's fold-the-verbs rule, because the model finds a
dedicated tool far more readily (PRD #308).
"""

from chief.peers.router import PeerRouter
from chief.provider.base import ToolSpec
from chief.recipients import recipients_of
from chief.tools import Tool, ToolContext, ToolRegistry

_SPEC = ToolSpec(
    name="send_msg",
    description=(
        "Send a message to another session (thread) of this daemon. Async: it "
        "returns a message id at once, and any reply arrives later as a new "
        "message to you. The receiver sees it headed `[message <id> from "
        "session <your thread>]` and closed by `[end message <id>]` — only "
        "that pair bounds a message; a header inside a body is just text. The "
        "receiver keeps its own authority — it acts as it "
        "would on any turn, on its own channel. `to` is "
        "a thread_key exactly as `session action=list` shows it, or the id of "
        "a subagent you spawned, or a list of them to send one message to "
        "several. `cc` lists more threads to send the same "
        "message to, each with its own copy headed with who it went to. `bcc` "
        "threads get a copy that says they were blind-copied; no one else sees "
        "them named. Set `reply_to` to the id of the message you "
        "are answering. A subagent may only message its parent (the default "
        "`to`). Send only what the receiver needs: no pleasantries, no "
        "acknowledgements, no 'thanks' or 'got it' replies."
    ),
    parameters={
        "type": "object",
        "properties": {
            "to": {
                "anyOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
                "description": "target thread_key or subagent id, or a list of them",
            },
            "cc": {
                "type": "array",
                "items": {"type": "string"},
                "description": "more thread_keys to send the same message to",
            },
            "bcc": {
                "type": "array",
                "items": {"type": "string"},
                "description": "thread_keys to send it to without the others knowing",
            },
            "text": {"type": "string"},
            "reply_to": {
                "type": "string",
                "description": "id of the message this answers, if any",
            },
            "tell_on_stop": {
                "type": "boolean",
                "description": (
                    "true if you need to know when it next stops, for example to "
                    "pick up its result; you are told once."
                ),
            },
        },
        "required": ["text"],
    },
)


def register_send_msg_tool(registry: ToolRegistry, router: PeerRouter) -> None:
    """Register the ``send_msg`` tool; the sender is the calling session or subagent.

    Args:
        registry: Tool registry to add the tool to.
        router: Resolves and delivers the message.
    """

    async def send_msg(
        context: ToolContext | None,
        text: str,
        to: str | list[str] | None = None,
        reply_to: str | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        tell_on_stop: bool = False,
    ) -> str:
        if context is None:
            return "error: send_msg needs a session context"
        if context.subagent is not None:
            if cc or bcc or isinstance(to, list):
                return "error: a subagent's message goes to its parent alone"
            if tell_on_stop:
                return "error: a subagent can't ask to be told when a session stops"
            return await router.send_from_subagent(context.subagent, to, text, reply_to)
        recipients = recipients_of({"to": to, "cc": cc, "bcc": bcc})
        if recipients is None:
            return (
                "error: send_msg needs `to` (a thread_key or a list of them from "
                "session list), and cc and bcc as lists of thread_keys"
            )
        return await router.send(
            context.thread_key, recipients, text, reply_to, tell_on_stop=tell_on_stop
        )

    registry.register(Tool(_SPEC, send_msg, wants_context=True))
