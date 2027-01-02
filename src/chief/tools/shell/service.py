"""The owner's ``shell`` tool: the registry-facing surface over the host shell.

The persistent shell itself is :mod:`chief.tools.shell.host`.
``register_shell_tool`` wires a single ``shell`` tool with ``wants_context=True`` so one
registered tool routes each call to its own thread's persistent shell by ``thread_key``.
``shell`` mutates the host and so is not read-only. The gate (:mod:`chief.gate`) runs it
outright while the shell is sandboxed; unsandboxed it is gated like any other tool.
The sandboxed shell has no network: a call that needs it comes back as
:class:`~chief.tools.NeedsNetwork` for the gate to grant
(:mod:`chief.tools.shell.network`). ``ShellService`` owns the shells and is closed
by the daemon at shutdown; the prompt-side labels live in
:mod:`chief.tools.shell.prompt`.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple

from chief.home import chief_home
from chief.permissions import ReadsAll
from chief.provider.base import ToolSpec
from chief.tools import NeedsNetwork, Tool, ToolContext, ToolRegistry
from chief.tools.shell.host import DROPPED, ShellHost
from chief.tools.shell.line import Answer
from chief.tools.shell.network import NetworkRules, names_app, network_needed
from chief.tools.shell.prompt import HOST_SHELL_CONTRACT
from chief.tools.shell.sandbox import Sandbox
from chief.tools.shell.walls import Walls


class ShellKey(NamedTuple):
    """Which shell a command runs in.

    What a shell may see follows its thread. So who else it is for has fields of its
    own, and never goes into the thread key: an agent can name a chat anything.

    Attributes:
        thread: The thread it belongs to; None for a caller that has none.
        subagents: Whether it is the one that thread's subagents share.
        schedule: The scheduled command it is for, if it is for one.
    """

    thread: str | None
    subagents: bool = False
    schedule: int | None = None


@dataclass
class ShellService:
    """Workspace + limits for the host shell; owns the live per-thread shells.

    Creates one :class:`~chief.tools.shell.host.ShellHost` lazily (so the shell
    binary is resolved only when a command actually runs). The daemon calls
    :meth:`aclose` at shutdown to tear the shells down cleanly.
    """

    workspace_dir: str
    timeout_seconds: float
    output_limit: int
    #: Shell argv to spawn (the sandboxed one from boot); None = bare shell.
    argv: tuple[str, ...] | None = None
    #: The same with a network, for a granted call; None = ``argv`` cuts nothing off.
    network_argv: tuple[str, ...] | None = None
    #: With a network and nothing else, for a chat whose permissions give it.
    internet_argv: tuple[str, ...] | None = None
    #: All again for a chat that may not read every chat, with what holds the others'
    #: messages hidden too; None hides nothing more.
    own_argv: tuple[str, ...] | None = None
    own_network_argv: tuple[str, ...] | None = None
    own_internet_argv: tuple[str, ...] | None = None
    #: Whether a thread may read every chat, asked on every call; None = none may.
    reads_all: ReadsAll | None = None
    #: Builds the walls of a chat with other people; None = every chat gets the
    #: walls above.
    guest_walls: Callable[[Walls], Sandbox] | None = None
    #: What a shell with other people behind it is walled off from, asked with its
    #: key on every call; None for the owner's. Unset = no shell sees anything of
    #: the workspace.
    walls_of: Callable[[ShellKey], Awaitable[Walls | None]] | None = None
    #: Where a thread's shell starts, asked on every call; None = the workspace.
    start_dir: Callable[[str], Awaitable[Path | None]] | None = None
    #: Answers what a thread's own shell asks over its line; set before the first run.
    answer: Answer | None = None
    _host: ShellHost | None = field(default=None, init=False, repr=False)
    #: The runs still looking up their shell's place and walls; a drop takes them out,
    #: and a kept command's run loses its chat.
    _looking: dict[object, ShellKey] = field(default_factory=dict, init=False)

    def set_limits(self, timeout_seconds: float, output_limit: int) -> None:
        """Change the time and output limits, of the live shells too.

        Args:
            timeout_seconds: Default seconds a command may run.
            output_limit: Per-stream cap on captured output.
        """
        self.timeout_seconds = timeout_seconds
        self.output_limit = output_limit
        if self._host is not None:
            self._host.set_limits(timeout_seconds, output_limit)

    def _ensure_host(self) -> ShellHost:
        if self._host is None:
            self._host = ShellHost(
                workdir=self.workspace_dir,
                timeout=self.timeout_seconds,
                output_limit=self.output_limit,
                argv=self.argv,
                answer=self._answer if self.answer else None,
            )
        return self._host

    async def _answer(self, key: ShellKey, ask: dict[str, Any]) -> dict[str, Any]:
        """Answer a shell as its thread."""
        if key.thread is None:
            return {"error": "this shell belongs to no chat"}
        assert self.answer is not None
        return await self.answer(key.thread, ask)

    async def _argv(
        self, key: ShellKey, *, network: bool, apps: bool = False
    ) -> tuple[str, ...] | None:
        """Pick the walls a shell runs in now."""
        walls: ShellService | Sandbox = self
        if self.guest_walls is not None:
            # A shell nobody places sees least: a wrong guess then hides a folder
            # rather than shows one.
            found = (
                Walls(closed=Path(self.workspace_dir))
                if self.walls_of is None
                else await self.walls_of(key)
            )
            if found is not None:
                # It reads the disk.
                walls = await asyncio.to_thread(self.guest_walls, found)
        wide, own = walls.argv, walls.own_argv
        if network:
            wide = (walls.network_argv if apps else walls.internet_argv) or wide
            own = (walls.own_network_argv if apps else walls.own_internet_argv) or own
        if own is None:
            return wide
        if key.thread is None or self.reads_all is None:
            return own
        return wide if await self.reads_all(key.thread) else own

    @property
    def offline(self) -> bool:
        """Whether the thread shells are cut off from the network."""
        return self.network_argv is not None

    @staticmethod
    def key_for(context: ToolContext | None) -> ShellKey:
        """Name the shell a tool call runs in.

        Args:
            context: Who made the call; None when that is not known.

        Returns:
            The thread's own shell, or the one its subagents share.
        """
        if context is None:
            return ShellKey(None)
        return ShellKey(context.thread_key, subagents=context.subagent is not None)

    async def _start(self, key: ShellKey) -> str | None:
        """Look up where a shell starts; None for the workspace."""
        if self.start_dir is None or key.thread is None or key.schedule is not None:
            return None
        folder = await self.start_dir(key.thread)
        return None if folder is None else str(folder)

    async def cwd(self, shell: str | ShellKey) -> str:
        """Where a shell's next command would run.

        Args:
            shell: The shell asked about; a thread key names the thread's own.

        Returns:
            The directory.
        """
        key = shell if isinstance(shell, ShellKey) else ShellKey(shell)
        return await self._ensure_host().cwd(
            key, await self._start(key), await self._argv(key, network=False)
        )

    async def run(
        self,
        shell: str | ShellKey,
        command: str,
        timeout: float | None = None,
        network_cwd: str | None = None,
        *,
        apps: bool = False,
    ) -> dict[str, Any]:
        """Run one command on a persistent shell.

        Args:
            shell: The shell that runs it; a thread key names the thread's own.
            command: The command line.
            timeout: Overrides :attr:`timeout_seconds` for this call; None uses
                the configured default.
            network_cwd: Run instead with a network, one-shot, in this directory.
            apps: With ``network_cwd``, let it make other apps act too.

        Returns:
            The result as a dict (``stdout``, ``stderr``, ``exit_code``,
            ``truncated``).
        """
        key = shell if isinstance(shell, ShellKey) else ShellKey(shell)
        run = object()
        self._looking[run] = key
        try:
            start = await self._start(key)
            argv = await self._argv(key, network=network_cwd is not None, apps=apps)
        finally:
            now = self._looking.pop(run, None)
        if now is None:  # its shell may not exist yet, so the host can't refuse it
            return DROPPED.as_dict()
        if now != key:  # its chat went meanwhile, and those walls were that chat's
            return await self.run(
                now, command, timeout=timeout, network_cwd=network_cwd, apps=apps
            )
        result = await self._ensure_host().execute(
            key,
            command,
            timeout=timeout,
            network_cwd=network_cwd,
            start=start,
            argv=argv,
        )
        return result.as_dict()

    def forget_chat(self, thread: str) -> None:
        """Close the shells of a chat that is gone, its subagents' too.

        A command schedule's shell that is running a command stays until that ends,
        as the delete may have kept it; :meth:`forget_schedule` closes one that
        ended. It gets no more answers.

        Args:
            thread: The chat; a later one by its name must not be asked for by a
                program of this one.
        """

        def kept(key: ShellKey) -> bool:
            return key.thread == thread and key.schedule is not None

        self._drop(lambda key: key.thread == thread and not kept(key))
        for run, key in self._looking.items():
            if kept(key):
                self._looking[run] = key._replace(thread=None)
        if self._host is not None:
            self._host.mute(kept)

    def forget_schedule(self, schedule_id: int) -> None:
        """Close the shell of a schedule that is gone.

        Args:
            schedule_id: The schedule.
        """
        self._drop(lambda key: key.schedule == schedule_id)

    def _drop(self, gone: Callable[[ShellKey], bool]) -> None:
        """Close the shells of the keys that are gone, and start none for them."""
        for run in [run for run, key in self._looking.items() if gone(key)]:
            del self._looking[run]
        if self._host is not None:
            self._host.drop(gone)

    async def aclose(self) -> None:
        """Terminate every live shell (clean teardown)."""
        if self._host is not None:
            await self._host.aclose()


_SHELL_SPEC = ToolSpec(
    name="shell",
    description=(
        "Run a shell command on the host and return its stdout/stderr and exit code. "
        "Shell state — environment variables, the current directory, background jobs — "
        "persists across calls within a thread (but not across a restart). When the "
        "owner stops a turn during a command, the shell ends too: its background jobs "
        "end, and its directory and variables are reset. The working "
        "directory starts at the instance dir (`{home}`), or in your git worktree if "
        f"you have one as a squad's member. {HOST_SHELL_CONTRACT} "
        "There is no network by default. A command that needs it is held for "
        "approval, unless the owner gave this chat the internet or took it away. It "
        "then runs in a fresh shell in the same directory, so set any variables it "
        "needs in the same command. Making another app act is always held."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The shell command to run on the host.",
            },
            "timeout": {
                "type": "number",
                "description": (
                    "Optional. Seconds before the command is killed. Defaults to 20; "
                    "raise it for genuinely slow work (installs, clones, builds). A "
                    "killed command returns exit code 124 and loses its shell state."
                ),
            },
        },
        "required": ["command"],
    },
)


async def _run_offline(
    service: ShellService,
    network: NetworkRules,
    key: ShellKey,
    command: str,
    timeout: float | None,
) -> str:
    """Run a call that was granted no network, or hold it for one."""
    if network.known(command):
        held = network_needed(command)
        here = await service.cwd(key)
        return NeedsNetwork(held, cwd=here, apps=names_app(command))
    # Read before the command runs, so its own ``cd`` can't move a rerun.
    cwd = await service.cwd(key) if service.offline else None
    result = await service.run(key, command, timeout=timeout)
    formatted = _format_shell_result(result)
    if cwd is not None and network.failed(result):
        return NeedsNetwork(formatted, cwd=cwd, apps=network.wants_apps(result))
    return formatted


def register_shell_tool(
    registry: ToolRegistry,
    service: ShellService,
    network: NetworkRules | None = None,
) -> None:
    """Register the single ``shell`` tool, routing each call to its thread's shell.

    A spawn failure surfaces as an error string, never a raise.

    Args:
        registry: The registry to add the tool to.
        service: Owns the persistent shells.
        network: Which calls to hold for a network grant; None holds none.
    """

    # wants_context delivers the calling ToolContext so one registered tool
    # addresses every thread's own persistent shell by thread_key.
    async def shell(
        command: str,
        timeout: float | None = None,
        context: ToolContext | None = None,
    ) -> str:
        key = service.key_for(context)
        granted = None if context is None else context.network_cwd
        try:
            if network is not None and granted is None:
                return await _run_offline(service, network, key, command, timeout)
            apps = context is not None and context.apps
            result = await service.run(
                key, command, timeout=timeout, network_cwd=granted, apps=apps
            )
        except Exception as exc:  # shell spawn failed — surface, don't crash the loop
            return f"error: shell unavailable: {exc}"
        formatted = _format_shell_result(result)
        if granted is not None and not apps and network and network.wants_apps(result):
            return NeedsNetwork(formatted, cwd=granted, apps=True)
        return formatted

    home = str(chief_home())
    spec = replace(
        _SHELL_SPEC, description=_SHELL_SPEC.description.replace("{home}", home)
    )
    registry.register(Tool(spec, shell, wants_context=True))


def _format_shell_result(result: dict[str, Any]) -> str:
    """Render a shell result dict as the model-visible string the tool returns.

    Args:
        result: A shell result dict (``stdout``, ``stderr``, ``exit_code``,
            ``truncated``).

    Returns:
        stdout first, then ``[stderr]`` / ``[exit code N]`` / ``[output
        truncated]`` sections only when they carry signal.
    """
    stdout = str(result.get("stdout", ""))
    stderr = str(result.get("stderr", ""))
    exit_code = int(result.get("exit_code", 0))
    truncated = bool(result.get("truncated", False))
    segments: list[str] = []
    if stdout:
        segments.append(stdout)
    if stderr:
        segments.append(f"[stderr]\n{stderr}")
    if exit_code != 0:
        segments.append(f"[exit code {exit_code}]")
    if truncated:
        segments.append("[output truncated]")
    return "\n".join(segments) if segments else "(no output)"
