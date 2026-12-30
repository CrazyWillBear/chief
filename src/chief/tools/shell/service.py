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

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from chief.home import chief_home
from chief.provider.base import ToolSpec
from chief.tools import NeedsNetwork, Tool, ToolContext, ToolRegistry
from chief.tools.shell.host import ShellHost
from chief.tools.shell.network import NetworkRules, network_needed
from chief.tools.shell.prompt import HOST_SHELL_CONTRACT

#: The shell of callers with no thread, and of subagents whose parent has no worktree.
_SHARED = "default"
_SUBAGENTS_OF = "subagents of "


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
    #: Where a thread's shell starts, asked on every call; None = the workspace.
    start_dir: Callable[[str], Awaitable[Path | None]] | None = None
    _host: ShellHost | None = field(default=None, init=False, repr=False)

    def _ensure_host(self) -> ShellHost:
        if self._host is None:
            self._host = ShellHost(
                workdir=self.workspace_dir,
                timeout=self.timeout_seconds,
                output_limit=self.output_limit,
                argv=self.argv,
                network_argv=self.network_argv,
            )
        return self._host

    @property
    def offline(self) -> bool:
        """Whether the thread shells are cut off from the network."""
        return self.network_argv is not None

    async def key_for(self, context: ToolContext | None) -> str:
        """Name the shell a tool call runs in.

        Args:
            context: Who made the call; None when that is not known.

        Returns:
            The thread's own key. Subagents share one shell, or one per parent
            when the parent's shell starts somewhere of its own.
        """
        if context is None:
            return _SHARED
        if context.subagent is None:
            return context.thread_key
        key = _SUBAGENTS_OF + context.thread_key
        return key if await self._start(key) else _SHARED

    async def _start(self, key: str) -> str | None:
        """Look up where a shell starts; None for the workspace."""
        if self.start_dir is None:
            return None
        folder = await self.start_dir(key.removeprefix(_SUBAGENTS_OF))
        return None if folder is None else str(folder)

    async def cwd(self, thread_key: str) -> str:
        """Where a thread's next command would run.

        Args:
            thread_key: The thread whose shell is asked.

        Returns:
            The directory.
        """
        return await self._ensure_host().cwd(thread_key, await self._start(thread_key))

    async def run(
        self,
        thread_key: str,
        command: str,
        timeout: float | None = None,
        network_cwd: str | None = None,
    ) -> dict[str, Any]:
        """Run one command on a thread's persistent shell.

        Args:
            thread_key: The thread whose shell runs the command.
            command: The command line.
            timeout: Overrides :attr:`timeout_seconds` for this call; None uses
                the configured default.
            network_cwd: Run instead with a network, one-shot, in this directory.

        Returns:
            The result as a dict (``stdout``, ``stderr``, ``exit_code``,
            ``truncated``).
        """
        result = await self._ensure_host().execute(
            thread_key,
            command,
            timeout=timeout,
            network_cwd=network_cwd,
            start=await self._start(thread_key),
        )
        return result.as_dict()

    async def aclose(self) -> None:
        """Terminate every live shell (clean teardown)."""
        if self._host is not None:
            await self._host.aclose()


_SHELL_SPEC = ToolSpec(
    name="shell",
    description=(
        "Run a shell command on the host and return its stdout/stderr and exit code. "
        "Shell state — environment variables, the current directory, background jobs — "
        "persists across calls within a thread (but not across a restart). The working "
        "directory starts at the instance dir (`{home}`), or in your git worktree if "
        f"you have one as a squad's member. {HOST_SHELL_CONTRACT} "
        "There is no network by default. A command that needs it is held for "
        "approval and then runs in a fresh shell in the same directory, so set any "
        "variables it needs in the same command."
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


#: A pre-flight over the raw command string: return a refusal message to block
#: the command, or ``None`` to let it run. Guards are mechanical seatbelts for
#: hazards prompts alone can't be trusted to prevent — keep them few and specific.
ShellGuard = Callable[[str], str | None]

#: Exit code reported for a command a guard refused — nothing ran.
GUARD_REFUSED_EXIT_CODE = 126


def refuse(guards: Sequence[ShellGuard], command: str) -> str | None:
    """Find the first guard that refuses a command.

    Args:
        guards: The guards to consult, in order.
        command: The raw command string.

    Returns:
        The first refusal message, or None when every guard passes.
    """
    for guard in guards:
        refusal = guard(command)
        if refusal is not None:
            return refusal
    return None


def guarded_runner(
    service: "ShellService", guards: Sequence[ShellGuard] = ()
) -> Callable[[str, str], Awaitable[dict[str, Any]]]:
    """Wrap :meth:`ShellService.run` so an unattended caller gets the guards too.

    Args:
        service: The shell service to run commands on.
        guards: The guards a command must pass first.

    Returns:
        A ``(thread_key, command)`` runner whose refusal is a normal result dict
        (exit code 126), never a raise.
    """

    # The guards are wired into the shell tool only, so a caller reaching
    # ShellService.run directly (cron's command schedules) would otherwise bypass
    # them, with nobody watching.
    async def run(thread_key: str, command: str) -> dict[str, Any]:
        refusal = refuse(guards, command)
        if refusal is not None:
            return {
                "stdout": "",
                "stderr": refusal,
                "exit_code": GUARD_REFUSED_EXIT_CODE,
                "truncated": False,
            }
        return await service.run(thread_key, command)

    return run


async def _run_offline(
    service: ShellService,
    network: NetworkRules,
    thread_key: str,
    command: str,
    timeout: float | None,
) -> str:
    """Run a call that was granted no network, or hold it for one."""
    if network.known(command):
        held = network_needed(command)
        return NeedsNetwork(held, cwd=await service.cwd(thread_key))
    # Read before the command runs, so its own ``cd`` can't move a rerun.
    cwd = await service.cwd(thread_key) if service.offline else None
    result = await service.run(thread_key, command, timeout=timeout)
    formatted = _format_shell_result(result)
    if cwd is not None and network.failed(result):
        return NeedsNetwork(formatted, cwd=cwd)
    return formatted


def register_shell_tool(
    registry: ToolRegistry,
    service: ShellService,
    guards: Sequence[ShellGuard] = (),
    network: NetworkRules | None = None,
) -> None:
    """Register the single ``shell`` tool, routing each call to its thread's shell.

    A spawn failure surfaces as an error string, never a raise.

    Args:
        registry: The registry to add the tool to.
        service: Owns the persistent shells.
        guards: Guards a command must pass before it runs.
        network: Which calls to hold for a network grant; None holds none.
    """

    # wants_context delivers the calling ToolContext so one registered tool
    # addresses every thread's own persistent shell by thread_key.
    async def shell(
        command: str,
        timeout: float | None = None,
        context: ToolContext | None = None,
    ) -> str:
        refusal = refuse(guards, command)
        if refusal is not None:
            return refusal
        thread_key = await service.key_for(context)
        granted = None if context is None else context.network_cwd
        try:
            if network is not None and granted is None:
                return await _run_offline(
                    service, network, thread_key, command, timeout
                )
            result = await service.run(
                thread_key, command, timeout=timeout, network_cwd=granted
            )
        except Exception as exc:  # shell spawn failed — surface, don't crash the loop
            return f"error: shell unavailable: {exc}"
        return _format_shell_result(result)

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
