"""Native tool interface: in-process tools the agent can call.

Tool handlers are async callables taking keyword arguments from the model's
tool call and returning a string result. Dispatch never raises on bad calls —
errors come back as model-visible result strings so the loop can self-correct.
"""

import fnmatch
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Protocol

from chief.provider.base import ToolCall, ToolSpec

logger = logging.getLogger(__name__)

ToolHandler = Callable[..., Awaitable[str]]


@dataclass(frozen=True)
class ToolContext:
    """Where a tool call came from; injected into tools that want it.

    ``subagent`` is the run id when a subagent made the call: ``thread_key`` and
    ``channel`` are then its parent's, so cards and wakes land on the parent.
    ``network_cwd`` is set by the gate alone, on a shell call it granted network:
    the directory the call was made in. ``apps`` says that grant lets the call make
    other apps act too. ``schedules`` is set by the gate alone too, on a call the owner
    approved on a card: the identities of the schedules that card named, in id order.
    So is ``stored``, on an approved move of a schedule or monitor: what the card
    showed its row holds. And so is ``granted``, on an approved spawn: the tools
    beyond its chat's that the card listed. So is ``replaces``, on an approved
    suggestion: the text the card showed. ``addressee`` is set by the gate as it
    raises the card of a message: whom the message is for. So is ``answered``, for
    a card that wants to hear of the owner's answer.
    """

    thread_key: str
    channel: str
    subagent: str | None = None
    network_cwd: str | None = None
    apps: bool = False
    schedules: tuple[str, ...] | None = None
    stored: Mapping[str, object] | None = None
    granted: tuple[str, ...] = ()
    replaces: str | None = None
    addressee: str = ""
    answered: Callable[[], None] | None = None


class NeedsNetwork(str):
    """A shell result saying the call needs the network, for the gate to act on.

    A ``str`` subclass, so model output (always a plain ``str``) can't forge it.
    ``cwd`` is the directory the call was made in; ``apps`` says that it wants to
    make another app act, which a network alone does not let it.
    """

    cwd: str
    apps: bool

    def __new__(cls, text: str, cwd: str, *, apps: bool = False) -> "NeedsNetwork":
        """Build the result.

        Args:
            text: What a caller outside the gate sees.
            cwd: The directory the call was made in.
            apps: Whether it wants to make another app act.

        Returns:
            The marked string.
        """
        result = super().__new__(cls, text)
        result.cwd = cwd
        result.apps = apps
        return result


class SentText(str):
    """The result of a call that sent the owner a text.

    ``at`` is when the send began, in epoch seconds.
    """

    at: float

    def __new__(cls, text: str, at: float) -> "SentText":
        """Build the result.

        Args:
            text: What the model is told.
            at: When the send began, in epoch seconds.

        Returns:
            The marked string.
        """
        result = super().__new__(cls, text)
        result.at = at
        return result


@dataclass(frozen=True)
class Tool:
    """A registered native tool: its spec plus the coroutine that runs it.

    ``wants_context`` handlers receive a ``context`` keyword with the calling
    session's ToolContext (e.g. so a monitor can wake its own thread).
    """

    spec: ToolSpec
    handler: ToolHandler
    wants_context: bool = False


class ToolDispatcher(Protocol):
    """What the tool loop needs: specs for the model, dispatch for its calls."""

    def specs(self) -> list[ToolSpec]:
        """Return the tool specs to show the model."""
        ...

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Run one tool call and return its result string."""
        ...


def matches(
    tool: str, patterns: tuple[str, ...], servers: Mapping[str, str] | None = None
) -> bool:
    """Whether a tool name matches any fnmatch glob (case-sensitive).

    Args:
        tool: The tool's name.
        patterns: The globs. ``server:<name>`` stands for that MCP server's tools.
        servers: Each MCP tool's server name, for the ``server:`` patterns.

    Returns:
        True when any pattern matches.
    """
    server = (servers or {}).get(tool)
    if server is not None and f"server:{server}" in patterns:
        return True
    return any(fnmatch.fnmatchcase(tool, pattern) for pattern in patterns)


def group_admits(
    tool: str,
    allow: tuple[str, ...],
    deny: tuple[str, ...],
    servers: Mapping[str, str] | None = None,
) -> bool:
    """Whether a permission group's lists let a tool in.

    ``deny`` beats ``allow``, but for a tool ``allow`` names exactly: that one stays in
    when ``deny`` leaves out the rest of its server.

    Args:
        tool: The tool's name.
        allow: The group's ``allow``.
        deny: The group's ``deny``.
        servers: As for :func:`matches`.
    """
    if tool in allow:
        deny = tuple(entry for entry in deny if not entry.startswith("server:"))
    return matches(tool, allow, servers) and not matches(tool, deny, servers)


class FilteredDispatcher:
    """A ToolDispatcher that shows and runs only the tools ``allowed`` admits.

    Subclasses define ``allowed`` and the ``refusal`` returned (``{name}`` is
    the tool) when the model calls a tool it was not shown.
    """

    refusal = "error: tool '{name}' is not available here"

    def __init__(self, inner: ToolDispatcher) -> None:
        """Wrap a dispatcher.

        Args:
            inner: The dispatcher being filtered.
        """
        self._inner = inner

    def allowed(self, name: str) -> bool:
        """Whether a tool is shown and runnable; every tool by default.

        Args:
            name: The tool's name.

        Returns:
            True to admit it.
        """
        return True

    def specs(self) -> list[ToolSpec]:
        """List the specs of the admitted tools.

        Returns:
            The inner dispatcher's specs, minus the filtered ones.
        """
        return [s for s in self._inner.specs() if self.allowed(s.name)]

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Run an admitted tool call, refusing any other.

        Args:
            call: The tool call the model made.
            context: Passed through to the inner dispatcher.

        Returns:
            The tool's result, or the refusal for a filtered tool.
        """
        if not self.allowed(call.name):
            return self.refusal.format(name=call.name)
        return await self._inner.dispatch(call, context)


class OfferScope(FilteredDispatcher):
    """Shows and runs some tools only while the session may be offered them."""

    def __init__(
        self,
        inner: ToolDispatcher,
        offers: Mapping[str, Callable[[], bool]],
        admits: Callable[[str], bool] | None = None,
        notes: Mapping[str, Callable[[], str]] | None = None,
    ) -> None:
        """Wrap a session's tools.

        Args:
            inner: The tools being filtered.
            offers: Maps a tool's name to whether the session is offered it now;
                a tool not named always is.
            admits: Asked each time whether the session's tool set holds a name;
                None holds every tool.
            notes: Maps a tool's name to a function whose text is added to the
                tool's description, read at each listing.
        """
        super().__init__(inner)
        self._offers = offers
        self._admits = admits
        self._notes = {} if notes is None else notes

    def allowed(self, name: str) -> bool:
        """Whether a tool is shown and runnable now.

        Args:
            name: The tool's name.
        """
        in_set = self._admits is None or self._admits(name)
        return in_set and (name not in self._offers or self._offers[name]())

    def specs(self) -> list[ToolSpec]:
        """List the admitted tools' specs, with their notes added.

        Returns:
            The specs ``allowed`` admits; a noted one with its note appended.
        """
        return [self._noted(spec) for spec in super().specs()]

    def _noted(self, spec: ToolSpec) -> ToolSpec:
        note = self._notes.get(spec.name)
        if note is None:
            return spec
        return replace(spec, description=f"{spec.description} {note()}")


class ToolRegistry:
    """Holds the tools exposed to the model and dispatches its calls."""

    def __init__(self) -> None:
        """Start with no tools registered."""
        self._tools: dict[str, Tool] = {}
        self._off: dict[str, str] = {}

    def register(self, tool: Tool, *, replace: bool = False) -> None:
        """Add a tool to the registry.

        Args:
            tool: The tool to add.
            replace: Allow overwriting a tool of the same name (MCP reconnects
                re-register their tools).

        Raises:
            ValueError: If the name is already registered and ``replace`` is
                false.
        """
        if not replace and tool.spec.name in self._tools:
            raise ValueError(f"duplicate tool name: {tool.spec.name}")
        self._tools[tool.spec.name] = tool

    def turn_off(self, prefix: str, reason: str) -> None:
        """Say why a group of tools is not there, to a model that calls one.

        Args:
            prefix: What their names start with.
            reason: What the call returns as its error.
        """
        self._off[prefix] = reason

    def turn_on(self, prefix: str) -> None:
        """Take back what :meth:`turn_off` said of a group of tools.

        Args:
            prefix: What their names start with.
        """
        self._off.pop(prefix, None)

    def unregister(self, name: str) -> None:
        """Remove a tool; one that is not there is no error.

        Args:
            name: The tool's name.
        """
        self._tools.pop(name, None)

    def specs(self) -> list[ToolSpec]:
        """Return every registered tool spec, for the provider call."""
        return [tool.spec for tool in self._tools.values()]

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Run one tool call; any failure comes back as an error string.

        Args:
            call: The model's tool call.
            context: Where the call came from; passed only to tools that want it.

        Returns:
            The tool's result, or an ``error: …`` string for an unknown tool,
            bad arguments, or a failed handler.
        """
        tool = self._tools.get(call.name)
        if tool is None:
            for prefix, reason in self._off.items():
                if call.name.startswith(prefix):
                    return f"error: {reason}"
            names = ", ".join(sorted(self._tools)) or "(none)"
            return (
                f"error: unknown tool '{call.name}'. Your native tools are: "
                f"{names}. If '{call.name}' is a skill or a CLI, use "
                "load_skill or run it with the shell tool."
            )
        kwargs = dict(call.arguments)
        if tool.wants_context:
            kwargs["context"] = context
        try:
            return await tool.handler(**kwargs)
        except TypeError as exc:
            return f"error: bad arguments for '{call.name}': {exc}"
        except Exception as exc:
            logger.exception("tool %s failed with args %s", call.name, call.arguments)
            return f"error: tool '{call.name}' failed: {exc}"
