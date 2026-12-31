"""Agent-loop hooks: package-contributed context providers and turn observers.

A package ships a ``hooks`` module whose ``register(context, hooks)`` wires its
callables into the central :class:`HookRegistry`. Context hooks (pre_turn,
session_start) add name-attributed blocks just before the user's message,
saved into the transcript or not by their ``preserve_message`` flag; observers
(post_turn) watch finished turns. A ``post_tool`` hook stands between a tool
returning and the model reading it — it may annotate or veto, never rewrite.
A ``pre_tool`` hook decides a gray-zone call before the gate's card.
A ``scope`` hook reads the value an "always" rule is for.
Everything a hook may touch is the :class:`HookContext`; execution is
resilient (:mod:`chief.hooks.runner`).
"""

from chief.hooks.chats import chat_card_lines, tell_chat_ready
from chief.hooks.context import HookContext, TurnContext
from chief.hooks.messages import HookMessages, assemble_hook_messages
from chief.hooks.posttool import (
    Annotate,
    FailClosed,
    PostToolHook,
    PostToolVerdict,
    Veto,
    run_post_tool,
    tool_screener,
)
from chief.hooks.pretool import (
    PreToolHook,
    Ruling,
    Verdict,
    run_pre_tool,
    tool_decider,
)
from chief.hooks.registry import (
    ContextHook,
    HookRegistry,
    PackageHookRegistrar,
    PostTurnHook,
    PreTurnHook,
    SessionStartHook,
)
from chief.hooks.runner import (
    render_block,
    run_context_hooks,
    run_post_turn,
)
from chief.hooks.scope import ScopeHook, ScopeReader, scope_reader

__all__ = [
    "Annotate",
    "ContextHook",
    "FailClosed",
    "HookContext",
    "HookMessages",
    "HookRegistry",
    "PackageHookRegistrar",
    "PostToolHook",
    "PostToolVerdict",
    "PostTurnHook",
    "PreToolHook",
    "PreTurnHook",
    "Ruling",
    "ScopeHook",
    "ScopeReader",
    "SessionStartHook",
    "TurnContext",
    "Verdict",
    "Veto",
    "assemble_hook_messages",
    "chat_card_lines",
    "render_block",
    "run_context_hooks",
    "run_post_tool",
    "run_pre_tool",
    "run_post_turn",
    "scope_reader",
    "tell_chat_ready",
    "tool_decider",
    "tool_screener",
]
