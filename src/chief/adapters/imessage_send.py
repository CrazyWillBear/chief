"""iMessage outbound: the fixed JXA script the adapter's ``send()`` runs."""

import asyncio
from collections.abc import Awaitable, Callable

from chief.safebin import exe

RunJxa = Callable[[str, tuple[str, ...]], Awaitable[str]]

#: What the script returns when Messages took the text but never said it was sent.
TIMED_OUT = "timed out"
#: What the script returns when there is no way to reach the handle: nothing was sent.
UNREACHABLE = "unreachable"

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
    "  // Never fall back to SMS: with no iMessage account there is nowhere to send.\n"
    f"  if (account === undefined) return '{UNREACHABLE}';\n"
    "  const want = account.id() + ':' + argv[0];\n"
    "  let target = app.participants().find(function (p) {\n"
    "    try { return p.id() === want; } catch (e) { return false; }\n"
    "  });\n"
    "  if (target === undefined) {\n"
    "    // No participant yet, so look the handle up by name on this account only:\n"
    "    // the JXA form of AppleScript's `buddy <handle> of <service>`.\n"
    "    // byName also matches a contact's name, and an SMS sender ID can spell one,\n"
    "    // so only a phone number or an email address is looked up.\n"
    f"    if (!/^\\+?\\d+$|^\\S+@\\S+$/.test(argv[0])) return '{UNREACHABLE}';\n"
    "    target = account.participants.byName(argv[0]);\n"
    "  }\n"
    "  try {\n"
    "    app.send(argv[1], {to: target});\n"
    "  } catch (e) {\n"
    "    // errAETimeout, two minutes after the request: it may still go out.\n"
    f"    if (e.errorNumber === -1712) return '{TIMED_OUT}';\n"
    "    // errAENoSuchObject: the target doesn't exist, so nothing was sent.\n"
    f"    if (e.errorNumber === -1728) return '{UNREACHABLE}';\n"
    "    throw e;\n"
    "  }\n"
    "  return 'sent';\n"
    "}"
)


async def _run(program: str, *argv: str) -> str:
    """Run a program with arguments that are never spliced into a shell."""
    proc = await asyncio.create_subprocess_exec(
        exe(program),
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"{program} failed: {stderr.decode().strip()}")
    return stdout.decode().strip()


async def run_imsg_subprocess(*argv: str) -> str:
    """Run ``imsg`` with the given arguments; they are never spliced into a shell.

    Args:
        *argv: The arguments after the program's name.

    Returns:
        The program's stripped stdout.

    Raises:
        RuntimeError: If ``imsg`` exits non-zero.
    """
    return await _run("imsg", *argv)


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
    return await _run("osascript", "-l", "JavaScript", "-e", script, *argv)
