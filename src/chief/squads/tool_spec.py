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
        "ones made for it. Passing the member limit, removing the last member "
        "and deleting each ask the owner first."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "add", "remove", "delete", "members"],
            },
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
