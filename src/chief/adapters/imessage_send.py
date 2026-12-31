"""iMessage outbound: the fixed JXA script the adapter's ``send()`` runs."""

import asyncio
from collections.abc import Awaitable, Callable

from chief.safebin import exe

RunJxa = Callable[[str, tuple[str, ...]], Awaitable[str]]

#: What the script returns when Messages took the text but never said it was sent.
TIMED_OUT = "timed out"
#: What the script returns when there is no way to reach the handle: nothing was sent.
UNREACHABLE = "unreachable"
#: What the script returns when it sent to a handle it only found by name, or to
#: an 'any' chat, either of which Messages can still fail later as Not Delivered.
UNCONFIRMED = "unconfirmed"
#: What the script returns when Messages has no iMessage account: nothing was sent.
NO_ACCOUNT = "no account"

SEND_TEXT_SCRIPT = (
    "function run(argv) {\n"
    "  const app = Application('Messages');\n"
    "  // serviceType is an enum (whose() on a string throws -1700) and some\n"
    "  // accounts, participants and chats throw when read, so scan with try/catch.\n"
    "  const holds = (read) => {\n"
    "    try { return read(); } catch (e) { return false; }\n"
    "  };\n"
    "  // Resolve on iMessage accounts only, never SMS. app.participants spans\n"
    "  // every account, and once the SMS account is connected (text forwarding)\n"
    "  // its participant matches first, so replies went out as green SMS and\n"
    "  // failed (error 4, 'Not Delivered').\n"
    "  const all = app.accounts().filter(\n"
    "    (a) => holds(() => a.serviceType() === 'iMessage' && a.id()));\n"
    f"  if (all.length === 0) return '{NO_ACCOUNT}';\n"
    "  const enabled = all.filter((a) => holds(() => a.enabled()));\n"
    "  const accounts = enabled.length > 0 ? enabled : all;\n"
    "  const own = accounts.map((a) => a.id());\n"
    "  // Participant ids are '<account id>:<handle>'.\n"
    "  const want = own.map((id) => id + ':' + argv[0]);\n"
    "  const participants = app.participants();\n"
    "  const tried = ['participant'];\n"
    f"  const unreachable = () => '{UNREACHABLE}: ' + tried.join(', ');\n"
    "  let target = participants.find((p) => holds(() => want.includes(p.id())));\n"
    "  let late = false;\n"
    "  if (target === undefined) {\n"
    "    // A one-to-one chat can exist with no participant. Groups are ';+;'.\n"
    "    tried.push('chat');\n"
    "    const ids = ['iMessage;-;' + argv[0], 'any;-;' + argv[0]];\n"
    "    target = accounts.flatMap((a) => holds(() => a.chats()) || [])\n"
    "      .find((c) => holds(() => {\n"
    "        const id = c.id();\n"
    "        if (!ids.includes(id) || !own.includes(c.account().id()))\n"
    "          return false;\n"
    "        late = id.startsWith('any;');\n"
    "        return true;\n"
    "      }));\n"
    "  }\n"
    "  if (target === undefined) {\n"
    "    // byName also matches a contact's name, which an SMS sender ID can spell\n"
    "    // and which can look like a handle: only a phone number or an email\n"
    "    // address is looked up, and never one that names another participant.\n"
    "    const mine = own.map((id) => id + ':');\n"
    "    const namesake = () => participants.some((p) => holds(\n"
    "      () => mine.some((m) => p.id().startsWith(m))\n"
    "        && p.name().toLowerCase() === argv[0].toLowerCase()));\n"
    "    if (!/^\\+?\\d+$|^\\S+@\\S+$/.test(argv[0]) || namesake())\n"
    "      return unreachable();\n"
    "    // The JXA form of AppleScript's `buddy <handle> of <service>`.\n"
    "    tried.push('name');\n"
    "    late = true;\n"
    "    target = accounts[0].participants.byName(argv[0]);\n"
    "  }\n"
    "  try {\n"
    "    app.send(argv[1], {to: target});\n"
    "  } catch (e) {\n"
    "    // errAETimeout, two minutes after the request: it may still go out.\n"
    f"    if (e.errorNumber === -1712) return '{TIMED_OUT}';\n"
    "    // errAENoSuchObject: the target doesn't exist, so nothing was sent.\n"
    "    if (e.errorNumber === -1728) return unreachable();\n"
    "    throw e;\n"
    "  }\n"
    f"  return late ? '{UNCONFIRMED}' : 'sent';\n"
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
