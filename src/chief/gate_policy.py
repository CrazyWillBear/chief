"""The gate's code-enforced lists: which tools are never, approved or asked."""

import json
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from chief.config import AlwaysScope
from chief.gate_rules import CoreRules
from chief.provider.base import ToolCall
from chief.recipients import recipients_of
from chief.tools.shell.network import (
    command_parts,
    is_quiet_builtin,
    part_key,
    part_names_app,
    rule_key,
)

# The rule a card carries when this chat's "ask" rule raised it: once only, no "always".
ASK_HERE = "here:ask"
# The start of a shell rule: one per part of a command that wants the network.
SHELL_PREFIX = "shell: "
# The same of a part that may make other apps act too, which its text doesn't show.
APPS_PREFIX = "apps: "
# Scopes core gives its own tools; ``gate.always_scope`` for the same tool wins.
# A send's "always" covers exactly the recipients it names, copies included.
BUILTIN_ALWAYS_SCOPE: Mapping[str, AlwaysScope] = {
    "send_msg": AlwaysScope(args=("to", "cc", "bcc")),
}


class Decision(Enum):
    """What the gate does with a tool call."""

    NEVER = "never"
    APPROVED = "approved"
    ASK = "ask"


# Approved by core itself, not by config: the login tools only ever hand the owner
# a link or take back what the owner pasted, so a card would put a prompt in front
# of a flow the owner has already started; a withdrawal only cancels chief's own
# request; the owner asked for ``rollback`` without a card (#360); ``update``
# only switches to the configured source's tags and fetches the configured packages
# repo, and no argument names either (#363, #568). ``reload`` raises its own card,
# which says what changes, each time.
# ``never`` still wins.
CORE_APPROVED: frozenset[str] = frozenset(
    {
        "server_login",
        "server_login_complete",
        "withdraw_approval",
        "rollback",
        "update",
        "reload",
    }
)


def _names_every_recipient(call: ToolCall, entry: AlwaysScope) -> bool:
    """Say whether a rule's arguments name every session a send goes to.

    A rule for a send covers only the recipients it names: a copy the rule's
    arguments leave out is never covered, so such a call saves nothing.
    """
    if call.name != "send_msg":
        return True
    recipients = recipients_of(call.arguments)
    if recipients is None:
        return False
    named = {"to"}
    if recipients.cc:
        named.add("cc")
    if recipients.bcc:
        named.add("bcc")
    return named <= set(entry.args)


def send_words(call: ToolCall) -> str | None:
    """Say in words which sessions a send copies, for a card's "always" note.

    Args:
        call: The call.

    Returns:
        ``only sends to web:a, cc web:b``; None for another tool or a malformed send.
    """
    recipients = recipients_of(call.arguments) if call.name == "send_msg" else None
    if recipients is None:
        return None
    return "only sends to " + ", ".join(
        [
            *recipients.to,
            *(f"cc {key}" for key in recipients.cc),
            *(f"bcc {key}" for key in recipients.bcc),
        ]
    )


def folder_rule(folder: Path) -> str:
    """Name the rule that lets a chat change files right in one folder.

    Args:
        folder: The folder, resolved.
    """
    return f"change files in {json.dumps(str(folder), ensure_ascii=False)}"


def recipient_rules(call: ToolCall) -> list[str]:
    """Name each session a send reaches, as an "ask" rule for one would.

    The "ask" side of :func:`_names_every_recipient`: a rule for one recipient
    cards every send that reaches it, in ``to``, ``cc`` or ``bcc``.

    Args:
        call: The call.

    Returns:
        ``send_msg(to="<thread>")`` for each session; none for another tool or
        a malformed send.
    """
    recipients = recipients_of(call.arguments) if call.name == "send_msg" else None
    if recipients is None:
        return []
    return [f"{call.name}(to={_rendered(key)})" for key in recipients.threads]


# The words a shell reads as one name. A quote, a path separator, an operator or
# ``=`` ends one, so ``sh -c 'cd x && git push'`` reads as its words.
_SHELL_WORD = re.compile(r"[A-Za-z0-9_.-]+")
# Characters a shell expands or globs, so the words it runs are not in the text.
_EXPANDS = re.compile(r"[${*?[]")
# Text whose glob characters stay as they are: a quoted string, where only ``$``
# still expands, and a link, which matches no file.
_NOT_A_GLOB = re.compile(r"""'[^']*'|"[^"]*"|\w+://[^\s;&|()<>]*""")


def shell_words_unreadable(command: str) -> bool:
    """Say whether a command expands or globs, so no rule can name its words."""
    text = _NOT_A_GLOB.sub(lambda m: "$" if "$" in m[0] else "", command)
    return _EXPANDS.search(text) is not None


def _command_words(command: str) -> list[list[str]]:
    """Return the command's words as written, and with quotes and escapes removed.

    ``git pu''sh`` and ``"gi"t push`` run ``git push``, so both readings count.
    """
    command = command.replace("\\\n", "")  # a line continuation joins its words
    readings = [command]
    try:
        readings.append(" ".join(shlex.split(command)))
    except ValueError:
        pass
    return [_SHELL_WORD.findall(text.lower()) for text in readings]


def shell_rule_matches(rule: str, command: str) -> bool:
    """Say whether a shell "ask" rule's words appear in order in a command.

    Read loosely on purpose, so a rule also cards a command that wraps its
    program (``sh -c``, ``timeout``, a path to it), splits it with quotes, or
    changes its case. It may card more than the command runs, which only ever asks.

    Args:
        rule: A ``shell: …`` rule.
        command: The command line.

    Returns:
        True when each of the rule's words comes after the one before it, in the
        command as written or with its quotes removed.
    """
    wanted = _SHELL_WORD.findall(rule.removeprefix(SHELL_PREFIX).lower())
    for words in _command_words(command):
        have = iter(words)
        if all(word in have for word in wanted):
            return True
    return False


def _shell_parts(command: str) -> list[tuple[str | None, str, bool]] | None:
    """Each part that needs a rule: that or None, its legacy one, if it names an app.

    Args:
        command: The command line.

    Returns:
        The parts; None for a command that can't be read or has no program.
    """
    parts = command_parts(command)
    if not parts:
        return None
    return [
        (_named(words), f"{SHELL_PREFIX}{part_key(words)}", part_names_app(words))
        for words in parts
        if not is_quiet_builtin(words)
    ]


def says_apps(command: str) -> bool:
    """Whether every part of a command line shows that it makes another app act.

    One that doesn't may be a script, so a yes to the command as it reads is not a
    yes to that.

    Args:
        command: The command line.
    """
    parts = _shell_parts(command) or []
    return bool(parts) and all(names_app for *_, names_app in parts)


def _apps_rule(rule: str) -> str:
    return f"{APPS_PREFIX}{rule.removeprefix(SHELL_PREFIX)}"


def _named(words: list[str]) -> str | None:
    key = rule_key(words)
    return None if key is None else f"{SHELL_PREFIX}{key}"


@dataclass
class GatePolicy:
    """The code-enforced lists and core rules; anything they don't settle asks.

    ``approved`` is a live set of rules — an "always allow" answer adds to it
    so the call stops asking for the rest of the process (and is persisted so it
    survives a restart). A rule is a tool name, ``shell: <program>
    <subcommand>`` for one part of a networked command, or ``<tool>(<scope>)``
    for a tool in ``always_scope``; a call matches by equality, so nothing is
    parsed back. A ``"*"`` entry matches every tool name (the config-driven
    "all tools" switch). Neither it nor a bare name covers a tool the config
    scopes, but a tool only core scopes (``send_msg``) keeps its bare name, so a
    plain rule saved before still approves it. ``never`` takes precedence over
    all of them.
    """

    never: frozenset[str] = frozenset()
    approved: set[str] = field(default_factory=set)
    rules: CoreRules = field(default_factory=CoreRules)
    always_scope: Mapping[str, AlwaysScope] = field(default_factory=dict)

    def decide(self, tool_name: str) -> Decision:
        """Classify a tool by the lists; ``never`` wins over every approval.

        Args:
            tool_name: Name of the tool being called.

        Returns:
            ``NEVER``, ``APPROVED``, or ``ASK`` when on neither list.
        """
        if tool_name in self.never:
            return Decision.NEVER
        if tool_name in CORE_APPROVED:
            return Decision.APPROVED
        named = "*" in self.approved or tool_name in self.approved
        if named and tool_name not in self.always_scope:
            return Decision.APPROVED
        return Decision.ASK

    def scope_for(self, tool_name: str) -> AlwaysScope | None:
        """The scope an "always" rule records for a tool: config first, then core's.

        Args:
            tool_name: Name of the tool.

        Returns:
            Its scope; None for a tool whose "always" is its name alone.
        """
        return self.always_scope.get(tool_name) or BUILTIN_ALWAYS_SCOPE.get(tool_name)

    def rule_for(self, call: ToolCall, scope: str | None) -> str | None:
        """Render the rule an "always" answer to a call records.

        Args:
            call: The call.
            scope: What the tool's scope hook read for it, if it has one.

        Returns:
            The rule; None for a hook-scoped tool with no value, and for a send
            with a recipient the rule does not name. Either saves nothing.
        """
        entry = self.scope_for(call.name)
        if entry is None:
            return call.name
        if entry.hook:
            return None if scope is None else f"{call.name}({scope})"
        if not _names_every_recipient(call, entry):
            return None
        # JSON-quoted, so no value can pass itself off as a second pair.
        pairs = ", ".join(
            f"{name}={_rendered(call.arguments.get(name))}" for name in entry.args
        )
        return f"{call.name}({pairs})"

    def copy_unnamed(self, call: ToolCall) -> bool:
        """Say whether a scoped send's rule would leave out a copy the send has.

        Args:
            call: The call.

        Returns:
            True for a send under an argument scope that does not name every
            recipient it goes to; such a rule saves nothing.
        """
        entry = self.scope_for(call.name)
        return (
            entry is not None
            and not entry.hook
            and not _names_every_recipient(call, entry)
        )

    def saved_rule(self, call: ToolCall, scope: str | None) -> str | None:
        """Find the scoped rule that already allows a call.

        Args:
            call: The call.
            scope: What the tool's scope hook read for it, if it has one.

        Returns:
            The matching rule; None for an unscoped tool or no match.
        """
        if self.scope_for(call.name) is None:
            return None
        rule = self.rule_for(call, scope)
        return rule if rule in self.approved else None

    def shell_rules(self, command: str, *, apps: bool = False) -> list[str] | None:
        """Name the rules a networked command needs, one per part.

        Args:
            command: The command line.
            apps: Whether it makes another app act. A part's rule then says so,
                unless the part itself does.

        Returns:
            The rules without repeats; [] when a part can't be named, or names an
            app where ``apps`` is False, so no "always" is offered; None for a
            command that can't be read.
        """
        parts = _shell_parts(command)
        if parts is None:
            return None
        if not apps and any(names_app for *_, names_app in parts):
            return []  # its rule would let that app act, which the card doesn't say
        rules = [
            _apps_rule(rule) if apps and not names_app else rule
            for rule, _, names_app in parts
            if rule is not None
        ]
        return list(dict.fromkeys(rules)) if len(rules) == len(parts) else []

    def shell_allowed(
        self,
        command: str,
        here: frozenset[str] = frozenset(),
        *,
        apps: bool = False,
    ) -> bool:
        """Say whether saved rules give a command the network.

        A part is covered by its rule, or by the rule it saved before runners were
        named, which still counts. A command with no part to check is not allowed.

        Args:
            command: The command line.
            here: The chat's own "allow" rules, which count as saved here.
            apps: Whether it makes another app act. Only a rule saved for that then
                covers a part that doesn't say so itself.

        Returns:
            True when every part is covered, saved or from this chat.
        """
        parts = _shell_parts(command) or []
        saved = self.approved | here
        return bool(parts) and all(
            any(
                (rule in saved and (names_app or not apps)) or _apps_rule(rule) in saved
                for rule in (named, legacy)
                if rule
            )
            for named, legacy, names_app in parts
        )

    def allow_always(self, rule: str) -> None:
        """Add a rule to the approved set for the rest of the process.

        Args:
            rule: What the owner chose to stop being asked about.
        """
        self.approved.add(rule)


def _rendered(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
