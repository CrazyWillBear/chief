"""Keep the installed ``chief`` launcher's body in step with the checkout.

install.sh writes the launcher as a header (the repo path, the uv path, the
instance home) and then appends :file:`launcher.sh`. ``chief update`` moves the
checkout on, so a new command such as ``chief squad`` reaches an old box here
without an install.sh rerun. The header stays: it holds this box's own values.
"""

import logging
import os
import shutil
import tempfile
from pathlib import Path

from chief.install.lifecycle import DEFAULT_LAUNCHER

logger = logging.getLogger(__name__)

BODY_SOURCE = Path(__file__).with_name("launcher.sh")
MARKER = 'cd "$REPO_DIR"'  # the body's first line; the header is everything above it


def refresh_launcher(launcher: Path | None = None) -> bool:
    """Replace the launcher's body with the checkout's, keeping its header.

    A launcher that is missing, has no marker, or can't be written is left as
    it is. A bash still running the old file keeps its copy, since the new
    one is renamed into place.

    Args:
        launcher: The installed launcher; defaults to ``~/.local/bin/chief``.

    Returns:
        ``True`` when the file was rewritten.
    """
    path = launcher or DEFAULT_LAUNCHER
    if not path.is_file():
        return False
    installed = path.read_text()
    lines = installed.splitlines(keepends=True)
    if f"{MARKER}\n" not in lines:
        return False
    header = "".join(lines[: lines.index(f"{MARKER}\n")])
    fresh = header + BODY_SOURCE.read_text()
    if fresh == installed:
        return False
    try:
        _replace(path, fresh)
    except OSError as exc:
        logger.warning("couldn't refresh the launcher at %s: %s", path, exc)
        return False
    return True


def _replace(path: Path, text: str) -> None:
    """Write ``text`` over ``path`` in one rename, keeping its mode."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as out:
            out.write(text)
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise
