"""The ``squad`` tool's schema, the part the model reads to choose its arguments."""

from chief.provider.base import ToolSpec

SQUAD_SPEC = ToolSpec(
    name="squad",
    description=(
        "Work with your squad, a team of sessions with one leader. `members` "
        "lists each session with its model, last activity and what it is doing. "
        "`create` makes a squad: lead_self=true makes you its leader; otherwise "
        "a new session leads it and gets `message` as its first message. `add` "
        "(leader only) adds `session` (a name or thread key; a new name makes a "
        "session) and sends it `message`. `remove` (leader only) takes `session` "
        "out of the squad; the session stays. `delete` (leader only) deletes the "
        "squad; its sessions stay unless the owner also approves deleting the "
        "ones made for it. Passing the member limit, removing the last member, "
        "removing a member while the squad is at its spend limit, and deleting "
        "each ask the owner first. `escalate` (leader only) asks the "
        "owner to approve a member's held call: `id` is the N in the #N you were "
        "told about, and `note` is what the owner should know. The owner sees the "
        "exact call; if they approve, it runs as the member made it and the member "
        "is told the result. Only the owner approves."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "add", "remove", "delete", "members", "escalate"],
            },
            "id": {"type": "integer", "description": "escalate: the N in #N"},
            "note": {"type": "string", "description": "escalate: for the owner"},
            "name": {
                "type": "string",
                "description": "the squad's name; optional, checked against yours",
            },
            "session": {
                "type": "string",
                "description": "add/remove: a session's name or thread key",
            },
            "message": {
                "type": "string",
                "description": "create/add: the first message the session gets",
            },
            "lead_self": {
                "type": "boolean",
                "description": "create: make you the leader instead of a new session",
            },
            "model": {
                "type": "string",
                "description": "create/add: model for a session made here",
            },
            "effort": {
                "type": "string",
                "description": "create/add: reasoning effort for a session made here",
            },
        },
        "required": ["action"],
    },
)
