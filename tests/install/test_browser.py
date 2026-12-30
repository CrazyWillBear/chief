"""What the installer adds for chief's browser."""

import platform as machine
import shutil
from pathlib import Path

import pytest

from chief.install import browser
from chief.install.browser import browser_steps


def _programs(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: name if name in names else None)
    monkeypatch.setattr(machine, "machine", lambda: "x86_64")


def _commands(platform: str) -> list[str]:
    steps, _ = browser_steps(platform, Path("/s"))
    return [" ".join(step.command()) for step in steps]


def test_debian_gets_chrome_and_a_virtual_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _programs(monkeypatch, "apt-get")
    download, update, install = _commands("linux")
    assert download.startswith("curl -fsSL -o /s/google-chrome.deb https://dl.google")
    assert update == "sudo apt-get update -qq"
    assert install == (
        "sudo apt-get install -y -qq xvfb xauth libgl1-mesa-dri /s/google-chrome.deb"
    )


def test_what_is_there_already_is_not_installed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _programs(monkeypatch, "apt-get", "google-chrome", "xvfb-run", "xauth")
    assert browser_steps("linux", tmp_path) == ((), None)
    _programs(monkeypatch, "apt-get", "google-chrome")
    assert not any("google" in command for command in _commands("linux"))
    monkeypatch.setattr(browser, "_MAC_APP", tmp_path)
    assert browser_steps("darwin", tmp_path) == ((), None)


def test_where_it_cannot_be_installed_the_owner_is_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _programs(monkeypatch)  # no apt-get
    steps, by_hand = browser_steps("linux", Path("/s"))
    assert steps == () and by_hand is not None and "xvfb-run" in by_hand
