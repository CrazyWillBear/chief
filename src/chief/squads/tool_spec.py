"""The ``squad`` tool's schema, the part the model reads to choose its arguments."""

from chief.provider.base import ToolSpec

SQUAD_SPEC = ToolSpec(
    name="squad",
    description=(
        "Work with your squad, a team of sessions with one leader. `members` "
        "lists each session with its model, last activity and what it is doing. "
        "`create` makes a squad: lead_self=true makes you its leader; otherwise "
        "a new session leads it, gets `message` as its first message, and reaches the "
        "owner through this chat. `add` "
        "(leader only) adds `session` (a name or thread key; a new name makes a "
        "session) and sends it `message`; temporary=true makes a new session for one "
        "job: it calls finish when done, you get its result, and it leaves. "
        "`remove` (leader only) takes `session` out of the squad; the session "
        "stays. `delete` (leader only) deletes the "
        "squad; its sessions stay unless the owner also approves deleting the "
        "ones made for it. Passing the member limit, adding an existing chat that "
        "has other people in it, that the owner turned auto mode off in or that has "
        "more than the squad's starting permission groups cover, removing the last "
        "member, "
        "removing a member while the squad is at its spend limit, and deleting "
        "each ask the owner first. `escalate` (leader only) asks the "
        "owner to approve a member's held call: `id` is the N in the #N you were "
        "told about, and `note` is what the owner should know. The owner sees the "
        "exact call; if they approve, it runs as the member made it and the member "
        "is told the result. Only the owner approves. `proxy` sets which session "
        "speaks to the owner for the leader of squad `name` (default: yours): "
        "`proxy` is on (the owner's primary thread), off (the leader's own chat) or "
        "a session; omitted reports it. A change asks the owner first. `repo` "
        "(leader only) sets the git repo the squad works on (`path`) and how its "
        "work lands (`landing`); each session then gets its own worktree and "
        "branch. With neither it shows them."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "create",
                    "add",
                    "remove",
                    "delete",
                    "members",
                    "escalate",
                    "proxy",
                    "repo",
                ],
            },
            "id": {"type": "integer", "description": "escalate: the N in #N"},
            "note": {"type": "string", "description": "escalate: for the owner"},
            "proxy": {
                "type": "string",
                "description": "proxy: on, off, or a session's name or thread key",
            },
            "path": {
                "type": "string",
                "description": "repo: the full path of a git repo with a commit",
            },
            "landing": {
                "type": "string",
                "description": (
                    "repo: how work lands, as the owner decided, e.g. 'open a pull "
                    "request' or 'merge into dev'"
                ),
            },
            "name": {
                "type": "string",
                "description": "the squad's name; only proxy takes another's",
            },
            "session": {
                "type": "string",
                "description": "add/remove: a session's name or thread key",
            },
            "message": {
                "type": "string",
                "description": "create/add: the first message the session gets",
            },
            "temporary": {
                "type": "boolean",
                "description": (
                    "add: make a session for the one job in `message`, which leaves "
                    "when it is done"
                ),
            },
            "lead_self": {
                "type": "boolean",
                "description": "create: make you the leader instead of a new session",
            },
            "keep_commands": {
                "type": "boolean",
                "description": (
                    "delete: keep the commands of the sessions it deletes running; "
                    "schedules that wake them end either way"
                ),
            },
            "model": {
                "type": "string",
                "description": "create/add: model or profile for a session made here",
            },
            "effort": {
                "type": "string",
                "description": "create/add: reasoning effort for a session made here",
            },
        },
        "required": ["action"],
    },
)
