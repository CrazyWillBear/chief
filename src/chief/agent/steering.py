"""What a tool or a permission lets the people in a chat steer, in words.

The web page and the panel warn with these before other people get more.
"""

from collections.abc import Iterable, Mapping
from typing import Final

from chief.agent.reply_reminder import GROUP_CHAT
from chief.agent.tool_names import FINISH, SEND_MSG, SQUAD_TASK
from chief.gate_rules import EXA_SERVER
from chief.permissions import Permissions, defaults
from chief.recipients import REPLY
from chief.skills import LOAD_SKILL
from chief.tools.registry import matches

EXA = f"server:{EXA_SERVER}"
# Every tool but these lets the people in a chat steer the owner's machine, chats or
# squads, so the panel warns about it: another MCP tool or one added later too.
_NOT_STEERABLE = (REPLY, SEND_MSG, EXA)
# The tools that change the machine, chief or other chats; the Permission groups page
# sets them apart, and orders the groups by how many of them each offers.
POWERFUL = frozenset(
    {
        "shell",
        "spawn_agent",
        "write_file",
        "edit_file",
        "session",
        "squad",
        "schedule",
        "monitor",
        "chat_setup",
        "switch_model",
        "restart",
        "reload",
        "rollback",
        "update",
    }
)
# What the panel warns with, for the tools with words of their own.
STEERS = {
    "shell": "terminal commands, which reach past this chat",
    "write_file": "writing files",
    "edit_file": "writing files",
    "read_file": "reading files",
    "session": "managing your chats",
    "squad": "running squads",
    FINISH: "squad reports",
    SQUAD_TASK: "squad reports",
    GROUP_CHAT: "group chats",
    LOAD_SKILL: "reading your skills",
}
STEERS_OTHER = "running actions on this machine or in your chats"
READS_ALL_CHATS = "reading all your chats"
#: What ``send_msg`` lets them steer where the owner set it to On.
SENDS_UNASKED = "messaging your own chats without asking"
#: The value of each permission that lets a chat's people steer more, in words.
PERMISSION_WORDS: Final = {
    "chats": ("all", READS_ALL_CHATS),
    "internet": ("yes", "using the internet from the terminal without asking"),
    "files": (
        "any",
        "reading every file chief can, other chats' settings included",
    ),
}


def worst_first(tools: Iterable[str]) -> list[str]:
    """Order tool names for a warning, the terminal first.

    Args:
        tools: The names.
    """
    order = list(STEERS)
    return sorted(tools, key=lambda t: order.index(t) if t in order else len(order))


def steer_words(tool: str, servers: Mapping[str, str] | None = None) -> str | None:
    """Say what a tool lets a chat's people steer, None for one that is safe.

    Args:
        tool: The tool's name, or a list's ``server:<name>`` entry.
        servers: Each MCP tool's server name.
    """
    if matches(tool, _NOT_STEERABLE, servers):
        return None
    return STEERS.get(tool, STEERS_OTHER)


def permission_words(
    permissions: Permissions, before: Permissions | None = None
) -> list[str]:
    """Say what permissions would let a chat's people steer that they can't now.

    Args:
        permissions: What the chat would have.
        before: What it has; None for what any chat with other people has.
    """
    had = (before or defaults(other_people=True)).entries()
    return [
        words
        for name, (wide, words) in PERMISSION_WORDS.items()
        if permissions.entries().get(name) == wide != had.get(name)
    ]
