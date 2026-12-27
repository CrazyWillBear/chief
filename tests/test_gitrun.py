"""How chief spawns git."""

import os
import sys

from chief.gitrun import run_git


def test_a_wrapped_git_is_cut_off_from_the_daemons_terminal() -> None:
    """A program a repo names must not reach what the owner types."""
    probe = "import os, sys; print(os.getsid(0) == os.getpid(), repr(sys.stdin.read()))"
    typed, keyboard = os.pipe()
    os.write(keyboard, b"typed by the owner")
    os.close(keyboard)
    saved = os.dup(0)
    os.dup2(typed, 0)
    try:
        done = run_git(None, timeout=30, wrap=(sys.executable, "-c", probe))
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(typed)
    assert done.stdout.strip() == "True ''"
