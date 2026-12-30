"""The Chrome chief's browser package drives, and what shows it on Linux.

Chief can't install these itself, since its account has no sudo. It is always a
real, visible Chrome: sites block a headless one. A Linux server has no screen,
so Xvfb gives it a virtual one, with Mesa drawing for WebGL.
"""

import platform as machine
import shutil
from pathlib import Path

from chief.install.account_steps import Step

_MAC_APP = Path("/Applications/Google Chrome.app")
_DEB_URL = "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"
_SCREEN_PACKAGES = ("xvfb", "xauth", "libgl1-mesa-dri")
_BY_HAND = (
    "install Google Chrome, Xvfb (xvfb-run), xauth and Mesa's drivers yourself: "
    "chief's browser needs all four"
)

__all__ = ["browser_steps"]


def browser_steps(platform: str, scratch: Path) -> tuple[tuple[Step, ...], str | None]:
    """Plan installing what chief's browser needs, skipping what is here already.

    Args:
        platform: ``sys.platform`` value: ``"darwin"`` or ``"linux"``.
        scratch: A directory for Chrome's package, readable by everyone.

    Returns:
        The steps, and what the owner must do by hand when they can't cover it.
    """
    if platform == "darwin":
        if _MAC_APP.exists():
            return (), None
        cask = ("brew", "install", "--cask", "google-chrome")
        by_hand = "install Google Chrome yourself, for chief's browser"
        return (Step("install Google Chrome", cask, fallback=by_hand),), None
    chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    if chrome and shutil.which("xvfb-run") and shutil.which("xauth"):
        return (), None
    # Google publishes this package for amd64 only.
    if not shutil.which("apt-get") or machine.machine() != "x86_64":
        return (), _BY_HAND
    deb = scratch / "google-chrome.deb"
    download = Step(
        "download Google Chrome", ("curl", "-fsSL", "-o", str(deb), _DEB_URL)
    )
    packages = (*_SCREEN_PACKAGES, *(() if chrome else (str(deb),)))
    return (
        *(() if chrome else (download,)),
        Step("refresh the package list", ("apt-get", "update", "-qq"), run_as="root"),
        Step(
            "install what chief's browser needs",
            ("apt-get", "install", "-y", "-qq", *packages),
            run_as="root",
        ),
    ), None
