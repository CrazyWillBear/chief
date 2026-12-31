"""The permission groups chief comes with (called lists in ``tool_sets``)."""

from chief.agent.reply_reminder import GROUP_CHAT
from chief.agent.steering import EXA
from chief.agent.tool_names import FINISH, SEND_MSG, SQUAD_TASK
from chief.config.schema import FULL, TEXTING, ToolProfile
from chief.permissions import Permissions
from chief.recipients import REPLY
from chief.skills import LOAD_SKILL

# Tools an owner's session always keeps: reporting back, and talking to the owner or
# a peer. Taking one away would leave a session unable to report.
REPORTING_TOOLS = frozenset({FINISH, SQUAD_TASK, GROUP_CHAT, SEND_MSG})

_BASIC = (
    EXA,
    LOAD_SKILL,
    "text_owner",
    "withdraw_approval",
    *sorted(REPORTING_TOOLS),
)
_FILE_OPS = ("read_file", "write_file", "edit_file")
# The built-in lists. config's tool_profiles may redefine any (config/coerce.py).
BUILT_IN_LISTS = {
    TEXTING: ToolProfile(allow=(REPLY, EXA, SEND_MSG)),
    "basic": ToolProfile(allow=_BASIC),
    "file-ops": ToolProfile(allow=_FILE_OPS),
    "developer": ToolProfile(allow=(*_BASIC, *_FILE_OPS, "shell", "spawn_agent")),
    FULL: ToolProfile(allow=("*",), permissions=Permissions(chats="all")),
}
