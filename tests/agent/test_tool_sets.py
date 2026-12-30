"""Which tools a session is offered: its Settings.yaml ``tools`` block, read live."""

from pathlib import Path

from chief.agent.tool_sets import REPORTING_TOOLS, ToolSets
from chief.persistence.session_files import SETTINGS_FILE, SessionFiles, session_dir


def _sets(root: Path, text: str | None = None) -> ToolSets:
    if text is not None:
        path = session_dir("cli:t", root)
        path.mkdir(parents=True, exist_ok=True)
        (path / SETTINGS_FILE).write_text(text)
    return ToolSets(SessionFiles(root))


def test_a_session_with_no_tools_setting_is_offered_every_tool(tmp_path: Path) -> None:
    assert _sets(tmp_path).admits("cli:t", "shell")


def test_an_off_tool_is_refused_and_the_rest_are_not(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    sets.set_off("cli:t", {"shell": "cli:lead"})
    assert not sets.admits("cli:t", "shell")
    assert sets.admits("cli:t", "web_fetch")
    assert sets.off("cli:t") == {"shell": "cli:lead"}


def test_a_set_offers_only_the_reporting_tools_and_its_on_names(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: research, on: [web_fetch]}\n")
    assert all(sets.admits("cli:t", name) for name in REPORTING_TOOLS | {"web_fetch"})
    assert not sets.admits("cli:t", "shell")


def test_an_off_name_is_refused_even_when_it_is_on(tmp_path: Path) -> None:
    sets = _sets(
        tmp_path,
        "tools: {set: research, on: [web_fetch], off: {web_fetch: owner}}\n",
    )
    assert not sets.admits("cli:t", "web_fetch")


def test_a_reporting_tool_is_offered_even_when_it_is_off(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    sets.set_off("cli:t", {"send_msg": "owner"})
    assert sets.admits("cli:t", "send_msg")


def test_a_bad_tools_setting_offers_only_the_reporting_tools(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {off: 3}\n")
    assert all(sets.admits("cli:t", name) for name in REPORTING_TOOLS)
    assert not sets.admits("cli:t", "shell")
    assert sets.off("cli:t") == {}
