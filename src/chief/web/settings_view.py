"""What the page's panel shows of one chat: every setting, as it counts now.

Each tool is On, Ask me each time, or Off. Off is the owner's ``tools`` entry
(``OWNER_HOLDER``); Ask is an ``ask`` rule under the tool's bare name. The reporting
tools are always On in the owner's own chat and never change there; in a chat with
other people the groups decide them too. A chat whose settings cannot be used, or has a
bad tools block, shows its tools as they are, and changes none of them.
"""

from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from chief.agent.group_compare import is_open
from chief.agent.manager import SessionManager
from chief.agent.mcp_globs import mcp_hidden, mcp_offered
from chief.agent.steering import SENDS_UNASKED, steer_words
from chief.agent.tool_names import SEND_MSG
from chief.agent.tool_sets import ToolSets, always_offered
from chief.autocompact_command import limit_text
from chief.model_settings import profile_fields
from chief.permissions import defaults
from chief.persistence.session_files import LOCKED_TOOLS, read_instructions
from chief.policy import Audience
from chief.web.tool_choices import SERVER

REPORTS_BACK = "Reports back, so it stays on."
NOT_OFFERED = "Not offered in this chat: its MCP settings leave it out."
OPT_IN = "Off unless a group names its service, or it is set to On here."
NO_WALLS = "Can't be set: commands here run without walls, so they are always online."
SENDS_ASK = "On lets it message your own chats without asking."


class SettingsView:
    """Reads one chat's settings for the panel; see the module docstring."""

    def __init__(
        self,
        manager: SessionManager,
        tool_sets: ToolSets,
        tool_names: Callable[[], list[str]],
        tool_servers: Mapping[str, str],
        audience: Audience,
        *,
        walled: bool = True,
    ) -> None:
        """Bind the panel to what holds the settings.

        Args:
            manager: Knows the chats and their settings files.
            tool_sets: Reads which tools a chat is offered, and by what.
            tool_names: Every registered tool name the panel lists.
            tool_servers: The MCP server each MCP tool belongs to, by tool name.
            audience: Tells whether a chat's surface is the owner's alone.
            walled: Whether the shell has a sandbox, without which every command has
                the internet.
        """
        self.walled = walled
        self._manager = manager
        self._files = manager.files
        self._sets = tool_sets
        self._tool_names = tool_names
        self._servers = tool_servers
        self._audience = audience

    async def read(self, thread: str) -> dict[str, Any] | None:
        """Return all the panel shows; None for a chat there is not.

        Args:
            thread: The chat.
        """
        channel = await self._manager.channel(thread)
        if channel is None:
            return None
        files = self._files
        others = self.other_people(channel, thread)
        seat = await self._manager.squads.seat(thread)
        text, problem = read_instructions(files.instructions_path(thread))
        limit = files.autocompact(thread)
        asks = files.rules(thread, "ask")
        defaults = self._manager.defaults
        profile = files.profile(thread)
        model = self._manager.model_of(thread)
        window = None
        if (compactor := self._manager.compactor) and await compactor.knows_window(
            model
        ):
            window = (await compactor.usage([], model))[1].window
        return {
            **profile_fields(defaults, profile),
            "window": window,
            "notices": self._notices(thread, others),
            "finished": thread in await self._manager.squads.finished(),
            "other_people": others,
            "name": files.name(thread),
            "made_by": await self._manager.made_by(thread),
            "squad": seat.name if seat else None,
            "groups": self._groups(thread, others),
            "steer": self._steer(thread, others, tools := self.tools(thread, others)),
            "tools": tools,
            "services_off": self.services_off(thread),
            "permissions": self._permissions(thread, others),
            "instructions": {"text": text, "problem": problem},
            "model": defaults.own(files.model(thread), thread),
            "default_model": defaults.inherited_model(profile),
            "effort": files.effort(thread),
            "autocompact": None if limit is None else limit_text(limit),
            "always_here": list(files.rules(thread, "allow")),
            "ask_rules": [rule for rule in asks if not _is_name(rule)],
            "auto": files.auto(thread),
            "locked": files.unusable(thread) is not None,
        }

    def other_people(self, channel: str, thread: str) -> bool:
        """Tell whether a chat reaches anyone but the owner."""
        return not self._audience(channel, thread)

    def steers(self, tool: str, state: str) -> str | None:
        """Say what a tool lets a chat's people steer; None for one that is safe.

        Args:
            tool: The tool's name.
            state: How the chat has it; ``send_msg`` steers nothing until it is On.
        """
        if tool == SEND_MSG and state == "on":
            return SENDS_UNASKED
        return steer_words(tool, self._servers)

    def newly_given(self, chat: str, others: bool, group: str) -> list[str]:
        """Name what a group would give a chat that it hasn't now.

        That is each tool, then each entry that also stands for tools to come.

        Args:
            chat: The chat.
            others: Whether it has other people in it.
            group: The group.
        """
        shown = self._manager.mcp.shown(chat)
        gains = [
            row["name"]
            for row in self.tools(chat, others)
            if row["base"] == "off"
            and row["holder"] is None
            and self._sets.offers(group, row["name"], shown)
        ]
        off = self._sets.off(chat)
        entries = self._sets.lists[group].allow
        return gains + [e for e in entries if is_open(e) and e not in off]

    def services_off(self, thread: str) -> dict[str, str]:
        """Return the MCP servers off as a whole in a chat, each with who took it."""
        return {
            name.removeprefix(SERVER): holder
            for name, holder in self._sets.off(thread).items()
            if name.startswith(SERVER)
        }

    def tools(self, thread: str, others: bool) -> list[dict[str, Any]]:
        """Return each listed tool, with what the chat really does with it.

        Args:
            thread: The chat.
            others: Whether it has other people in it.
        """
        frozen = self.frozen(thread)
        chosen = [group["name"] for group in self._groups(thread, others)]
        return [
            self._tool(name, thread, others, chosen, frozen=frozen)
            for name in self._listed(thread)
        ]

    def _tool(
        self, name: str, thread: str, others: bool, chosen: list[str], *, frozen: bool
    ) -> dict[str, Any]:
        """One tool: its state, which groups give it, and what the chat changed."""
        mcp = self._manager.mcp
        fixed = always_offered(name, other_people=others)
        shown, hidden = mcp.shown(thread), mcp.hidden(thread)
        hides = not fixed and mcp_hidden(name, mcp.registered, hidden)
        offered = fixed or mcp_offered(
            name,
            opt_in=mcp.opt_in,
            registered=mcp.registered,
            shown=shown,
            hidden=hidden,
            named=partial(self._sets.names_tool, thread, other_people=others),
        )
        asks = name in self._files.rules(thread, "ask")
        off, server = self._sets.off(thread), self._servers.get(name)
        holder = off.get(name) or off.get(f"{SERVER}{server}")
        groups = [group for group in chosen if self._sets.offers(group, name, shown)]
        # Sending from here to the owner's own chats asks until it is set to On.
        sends = others and name == SEND_MSG
        unasked = name in self._sets.added(thread, "unasked")
        # What it is where the chat itself says nothing of it.
        packaged = not groups and self._sets.package_gives(
            thread, name, other_people=others
        )
        given = groups or packaged
        base = "off" if hides or not given else "ask" if sends else "on"
        note = None
        if fixed:
            note = REPORTS_BACK
        elif hides:
            note = NOT_OFFERED
        elif not offered:
            note = OPT_IN
        elif sends:
            note = SENDS_ASK
        if not (offered and self._sets.admits(thread, name, other_people=others)):
            state = "off"
        elif asks or self._files.blocked(thread) or (sends and not unasked):
            state = "ask"
        else:
            state = "on"
        return {
            "name": name,
            "group": server or ("MCP tools" if name.startswith("mcp_") else "Built in"),
            "state": state,
            "base": base,
            "holder": holder if state == "off" else None,
            "editable": not (frozen or fixed or hides),
            "fixed": fixed,
            "note": note,
            "groups": groups,
            "packaged": packaged,
            "sends": sends,
            "changed": not (fixed or frozen)
            and (asks or unasked or name in off or state != base),
        }

    def _listed(self, thread: str) -> list[str]:
        """The registered tools, then any the chat names that none registers now."""
        names = self._tool_names()
        asked = filter(_is_name, self._files.rules(thread, "ask"))
        own = [*self._sets.added(thread), *self._sets.added(thread, "unasked")]
        off = filter(lambda name: not name.startswith(SERVER), self._sets.off(thread))
        named = [*off, *own, *asked]
        return [*names, *dict.fromkeys(name for name in named if name not in names)]

    def frozen(self, thread: str) -> bool:
        """Whether what the file says of tools can't be read, so can't be changed."""
        return (
            self._files.blocked(thread) is not None
            or self._files.tools(thread) is LOCKED_TOOLS
        )

    def _groups(self, thread: str, others: bool) -> list[dict[str, Any]]:
        """The chat's permission groups; ``missing`` ones give it nothing."""
        if self._files.tools(thread) is LOCKED_TOOLS:
            return []
        missing = self._sets.skipped(thread, other_people=others)
        return [
            {"name": name, "missing": name in missing}
            for name in self._sets.chosen(thread, other_people=others)
        ]

    def _steer(
        self, thread: str, others: bool, tools: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """What lets the other people here steer something, and what that is.

        That is each group, then each tool the chat has by its own name, which stays
        when the groups go.
        """
        if not others:
            return []
        steered = [
            {"group": group["name"], "words": self._sets.steerable([group["name"]])}
            for group in self._groups(thread, others)
        ]
        own = {*self._sets.added(thread), *self._sets.added(thread, "unasked")}
        for row in tools:
            name, state = row["name"], row["state"]
            if name in own and state != "off":
                words = self.steers(name, state)
                steered.append({"tool": name, "words": [words] if words else []})
        return [entry for entry in steered if entry["words"]]

    def _permissions(self, thread: str, others: bool) -> dict[str, dict[str, Any]]:
        """Each permission: the chat's own setting, what counts now, and its groups."""
        cut_off = self._manager.squads.cut_off(thread)
        now = self._sets.permissions(thread, other_people=others, cut_off=cut_off)
        bad = self._files.blocked(thread) or self._files.permissions_problem(thread)
        # A file that can't be used narrows the chat, which nobody chose.
        own = {} if bad else self._files.permissions(thread).entries()
        # Where members' talk is off, or the file is bad, no group widens the chat.
        groups = [] if cut_off or bad else self._groups(thread, others)
        gives = {
            group["name"]: self._sets.given(
                {"set": [group["name"]]}, other_people=others
            ).entries()
            for group in groups
        }
        widest = self._sets.given(
            self._files.tools(thread), other_people=others
        ).entries()
        default = defaults(other_people=others).entries()
        shown: dict[str, dict[str, Any]] = {
            name: {
                "set": own.get(name),
                "now": value,
                "from": [
                    group
                    for group, given in gives.items()
                    if given[name] == widest[name] != default[name]
                ],
            }
            for name, value in now.entries().items()
        }
        if not self.walled:
            shown["internet"]["unset"] = NO_WALLS
        return shown

    def _notices(self, thread: str, others: bool) -> list[str]:
        """Say what is wrong with a chat's settings and how to fix it, a line each."""
        messages = []
        path = self._files.settings_path(thread)
        if (reason := self._files.blocked(thread)) is not None:
            messages.append(
                f"Every call asks until this chat's settings are fixed: {reason}. "
                f"The file is {path}."
            )
        if self._files.tools(thread) is LOCKED_TOOLS:
            kept = "nothing is" if others else "only the reporting tools are"
            messages.append(
                f"This chat's tools setting is bad, so {kept} offered. "
                f"Fix {path} to change its tools here."
            )
        if (reason := self._files.permissions_problem(thread)) is not None:
            messages.append(
                f"{reason}, so this chat gets the narrowest. Fix {path} to change it."
            )
        return messages


def _is_name(rule: str) -> bool:
    """Whether an ask rule is a bare tool name, not one with arguments or parts."""
    return "(" not in rule and ":" not in rule
