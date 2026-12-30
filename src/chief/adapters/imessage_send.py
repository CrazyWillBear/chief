"""iMessage outbound: the fixed JXA script the adapter's ``send()`` runs."""

import asyncio
from collections.abc import Awaitable, Callable

from chief.safebin import exe

RunJxa = Callable[[str, tuple[str, ...]], Awaitable[str]]

SEND_TEXT_SCRIPT = (
    "function run(argv) {\n"
    "  const app = Application('Messages');\n"
    "  // Resolve on the iMessage account only. app.participants spans every\n"
    "  // account, and once the SMS account is connected (text forwarding) its\n"
    "  // participant matches first, so replies went out as green SMS and\n"
    "  // failed (error 4, 'Not Delivered').\n"
    "  // serviceType is an enum (whose() on a string throws -1700) and some\n"
    "  // accounts throw when read, so scan with try/catch. Participant ids are\n"
    "  // '<account id>:<handle>'.\n"
    "  const account = app.accounts().find(function (a) {\n"
    "    try { return a.serviceType() === 'iMessage'; } catch (e) { return false; }\n"
    "  });\n"
    "  const want = account.id() + ':' + argv[0];\n"
    "  let target = app.participants().find(function (p) {\n"
    "    try { return p.id() === want; } catch (e) { return false; }\n"
    "  });\n"
    "  if (target === undefined) {\n"
    "    target = account.participants.byId('iMessage;-;' + argv[0]);\n"
    "  }\n"
    "  app.send(argv[1], {to: target});\n"
    "  return 'sent';\n"
    "}"
)


async def run_imsg_subprocess(*argv: str) -> str:
    """Run ``imsg`` with the given arguments; they are never spliced into a shell.

    Args:
        *argv: The arguments after the program's name.

    Returns:
        The program's stripped stdout.

    Raises:
        RuntimeError: If ``imsg`` exits non-zero.
    """
    proc = await asyncio.create_subprocess_exec(
        exe("imsg"),
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"imsg failed: {stderr.decode().strip()}")
    return stdout.decode().strip()


async def run_jxa_subprocess(script: str, argv: tuple[str, ...]) -> str:
    """Run a JXA script via ``osascript``; script and argv are never spliced.

    Args:
        script: The JXA source.
        argv: Arguments passed to the script's ``run``.

    Returns:
        The script's stripped stdout.

    Raises:
        RuntimeError: If ``osascript`` exits non-zero.
    """
    proc = await asyncio.create_subprocess_exec(
        exe("osascript"),
        "-l",
        "JavaScript",
        "-e",
        script,
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"osascript failed: {stderr.decode().strip()}")
    return stdout.decode().strip()
