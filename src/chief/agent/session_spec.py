"""The ``session`` tool's schema, the part the model reads to choose its arguments."""

from chief.policy import RESULT_MODES
from chief.provider.base import ToolSpec

SESSION_SPEC = ToolSpec(
    name="session",
    description=(
        "Manage the threads (sessions) this daemon knows about. "
        "action=list takes nothing and reports every thread; `(owner)` marks "
        "a thread whose surface reaches only the owner, `(owner, primary)` "
        "the one to forward to the owner through. "
        "action=create needs `thread_key` (plus optional `channel`, defaulting "
        "to this thread's channel, or to web when this is an iMessage thread "
        "and the key is not a phone number, email, business (urn:...) or group "
        "id; pass `channel` for a named SMS sender such as AMAZON, whose key "
        "looks just like a chat name, and for any such number, email or id from a "
        "web or cli thread, since its chat can't be on those channels); it "
        "pre-registers the thread row so it shows up in list and the web "
        "cockpit. Optional overrides seed the thread: "
        "`policy` its live stream policy (deltas/tools booleans, results one "
        "of lazy|inline|off, send_guard), `model` its model (a configured alias "
        "or backend model id), `effort` its reasoning effort (e.g. "
        "low|medium|high; off sends none). model/effort only seed a NEW "
        "thread; on an existing one they error (use switch_model there). On an "
        "existing thread a `policy` updates its override (without one, create "
        "just reports the thread already exists). "
        "action=delete needs `thread_key` and removes the thread entirely. "
        "action=clear needs `thread_key` and wipes its transcript, keeping the "
        "row. delete/clear refuse your own thread and any thread mid-turn; "
        "delete refuses Main (web:main), and a squad's leader while the squad "
        "has members, and only a squad's leader may delete or clear its "
        "sessions. A delete also ends the schedules that wake the chat, and "
        "the commands it made, unless `keep_commands` is true (those then run "
        "on with no chat). The owner is carded first, the card says which "
        "schedules end and which stay, and the result names what ended. "
        "Neither works on a guarded session: only the owner can remove or "
        "unguard it. "
        "action=mcp sets which tools of `opt_in` MCP servers (hidden from "
        "every thread by default) a thread sees besides those its permission "
        "groups give: `mcp` is a list of globs over "
        "full tool names (e.g. mcp_big_*), [] hides them again, omitted reports "
        "the current list; `thread_key` defaults to this thread. Applies from "
        "that thread's next model call. A tool the thread's groups leave out "
        "stays out. "
        "action=mcp_hide is its opt-out mirror: `mcp` globs over full MCP tool "
        "names (any server) that thread never sees, winning over action=mcp; "
        "same [] / omitted / `thread_key` rules. Changing either list asks the "
        "owner on an approval card first; reporting it does not. "
        "action=tools takes tools away from a session you lead or made "
        "(`thread_key` required): `take` names tools to take from it, each "
        "marked as yours, and `give_back` names tools you took to return. "
        "Only you can give back what you took; the reporting tools (finish, "
        "squad_task, group_chat, send_msg) and a guarded session can't be "
        "changed. The session is told once, and the change applies to its "
        "next model call. "
        "action=proxy sets which session speaks to the owner for a web chat: "
        "`proxy` is on (the owner's primary thread), off (the chat itself) or a "
        "thread_key; omitted reports it; `thread_key` defaults to this thread. "
        "A change asks the owner on an approval card first."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "list",
                    "create",
                    "delete",
                    "clear",
                    "mcp",
                    "mcp_hide",
                    "tools",
                    "proxy",
                ],
            },
            "thread_key": {"type": "string"},
            "channel": {
                "type": "string",
                "description": "channel for create; see action=create for its default",
            },
            "policy": {
                "type": "object",
                "description": "create-only: seed the thread's stream policy",
                "properties": {
                    "deltas": {"type": "boolean"},
                    "tools": {"type": "boolean"},
                    "results": {"type": "string", "enum": list(RESULT_MODES)},
                    "send_guard": {"type": "boolean"},
                },
            },
            "model": {
                "type": "string",
                "description": "create-only: alias or model id the thread runs on",
            },
            "effort": {
                "type": "string",
                "description": "create-only: reasoning effort, or off",
            },
            "mcp": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "mcp: globs of opt-in MCP tools to show; "
                    "mcp_hide: globs of MCP tools to hide"
                ),
            },
            "take": {
                "type": "array",
                "items": {"type": "string"},
                "description": "tools-only: tool names to take from the session",
            },
            "give_back": {
                "type": "array",
                "items": {"type": "string"},
                "description": "tools-only: tool names you took, to return",
            },
            "proxy": {
                "type": "string",
                "description": "proxy-only: on, off or a session's thread_key",
            },
            "keep_commands": {
                "type": "boolean",
                "description": "delete-only: keep the chat's commands running",
            },
        },
        "required": ["action"],
    },
)
