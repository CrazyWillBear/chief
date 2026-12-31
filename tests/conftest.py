"""Shared fixtures.

``store`` gives each test its own sqlite *file* on the production engine
(NullPool). Do not "optimize" this to StaticPool / :memory: — a pooled
fixture shares one connection across concurrent sessions (#134).

``_isolate_installed_packages`` keeps ``build_app`` tests off the operator's
real install state; see its docstring — without it the suite's result depends
on which packages happen to be installed on the box running it.
"""

import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.agent.windows import WindowResolver
from chief.cron.service import CronService
from chief.handover import JOB_ENVS
from chief.home import code_dir
from chief.install import checkout
from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.store import MessageStore

_FIXTURE_VAULT = Path(__file__).parent / "fixtures" / "vault"


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> Iterator[None]:
    """Stop a run that has a browser test whose file doesn't say ``mark.browser``.

    scripts/check.sh finds the browser tests by that text, so one marked only from
    elsewhere (an import, a conftest hook) would run nowhere, with CI still green.
    """
    collected = list(items)  # before -m deselects any
    yield  # after every hook that adds a mark
    marked = {item.path for item in collected if item.get_closest_marker("browser")}
    unwritten = [p for p in sorted(marked) if "mark.browser" not in p.read_text()]
    if unwritten:
        names = ", ".join(map(str, unwritten))
        raise pytest.UsageError(
            f"write pytest.mark.browser in {names}: scripts/check.sh looks for it"
        )


@pytest.fixture
def _isolated(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Path]:
    """The folder of what the fixtures below keep out of ``tmp_path``.

    Kept only when the test fails, like ``tmp_path``. pytest would leave it until
    the whole run ends, and a booted daemon writes a git repo into it.
    """
    folder = tmp_path_factory.mktemp("isolated")
    failed_before = request.session.testsfailed
    yield folder
    if request.session.testsfailed == failed_before:
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolate_installed_packages(
    _isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point ``build_app``'s package discovery at empty dirs.

    ``chief.boot.hooks.build_hooks`` resolves the installed registry and the cloned
    package dir from cwd-relative module constants, so a test booting the real
    app loaded whatever the *operator* had installed. That made the suite's
    result a function of the box: green on a dev clone with no
    ``data/installed.yaml``, red on a deployed daemon whose installed hooks
    fire during a turn and consume the ``FakeProvider`` script. It bit for real
    — the obsidian-memory relevance gate went from one model call per firing to
    one per candidate, and eight `test_app` tests went red on the deployed box
    only, on a check that was green everywhere else.

    Tests that want a package loaded build the library explicitly with their
    own roots, so nothing legitimately depends on these constants.
    """
    empty = _isolated / "no-packages"
    empty.mkdir()
    monkeypatch.setattr("chief.boot.hooks.CLONED_PACKAGES_DIR", empty / "cloned")
    monkeypatch.setattr("chief.boot.hooks.INSTALLED_REGISTRY", empty / "installed.yaml")
    # Same reason: a box with a real TypeSafe key must not screen test traffic
    # over the network.
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def _isolate_chief_home(_isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the operator's real ``~/.chief``."""
    home = _isolated / "chief-home"
    home.mkdir()
    monkeypatch.setenv("CHIEF_HOME", str(home))
    # Registers the cwd, so a ``chdir`` by ``enter_home()`` is undone.
    monkeypatch.chdir(Path.cwd())


@pytest.fixture(autouse=True)
def _isolate_session_files(_isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep per-thread ``Settings.yaml`` writes out of the repo's own ``data/``."""
    sessions = _isolated / "sessions"
    sessions.mkdir()
    monkeypatch.setattr("chief.persistence.session_dirs.SESSIONS_DIR", sessions)


@pytest.fixture(autouse=True)
def _isolate_update_marker(_isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test its own update marker and lock for the checkout.

    They live in the checkout's git dir, so a test booting ``amain`` would
    otherwise settle, or revert, an update the developer's own checkout holds. It
    would also take the lock of a test in another process for an update under way,
    and restart once that ends.
    """
    mine = _isolated / "git-dir"
    mine.mkdir()
    real = checkout.git_path

    def git_path(repo_dir: Path, name: str) -> Path:
        return mine / name if repo_dir == code_dir() else real(repo_dir, name)

    monkeypatch.setattr(checkout, "git_path", git_path)


@pytest.fixture(autouse=True)
def _no_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test that would really restart, which replaces the whole test run.

    The daemon that takes its place has pytest-timeout's timer but not its handler,
    so the run dies half a minute later without a word.
    """

    def execv(path: str, argv: list[str]) -> None:
        pytest.fail(f"a test tried to exec {argv}")

    monkeypatch.setattr(os, "execv", execv)


@pytest.fixture(autouse=True)
def _run_as_developer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a booted ``amain`` run as whoever runs the tests, not chief's account."""
    monkeypatch.setenv("CHIEF_DEV", "1")


@pytest.fixture(autouse=True)
def _one_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test a chief with one job, though the tests may run from one with two."""
    for name in JOB_ENVS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _isolate_update_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep booted apps off the real update check: no git fetch, no notice.

    A newer release on the origin would add a ``<hook source="core">`` message to
    whichever session is running, which no boot test is about. Tests that call
    ``chief.install.updatecheck`` directly still get the real function.
    """

    async def no_notice(turn: object) -> None:
        return None

    monkeypatch.setattr(
        "chief.boot.hooks.session_start_notice", lambda *args, **kwargs: no_notice
    )


@pytest.fixture(autouse=True)
def _isolate_model_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep booted apps off OpenRouter's model list; the default window applies.

    That is also what they get with a network: no test model is on the list. A
    resolver given its own client (``tests/agent/test_windows.py``) still fetches.
    """
    fetch = WindowResolver._fetch

    async def offline(self: WindowResolver) -> dict[str, int] | None:
        return await fetch(self) if self._client is not None else None

    monkeypatch.setattr(WindowResolver, "_fetch", offline)


@pytest.fixture(autouse=True)
def _unpin_programs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the safe-program lookup a test booting ``amain`` arms process-wide."""
    monkeypatch.setattr("chief.safebin._pinned", None)


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(tmp_path / "chief.db")
    await init_schema(engine)
    yield engine
    await engine.dispose()


@pytest.fixture
def sock_path() -> Iterator[Path]:
    """A short AF_UNIX socket path.

    macOS caps ``sun_path`` at ~104 bytes, and pytest's ``tmp_path`` lives
    under ``/private/var/folders/...`` which overflows it (``OSError: AF_UNIX
    path too long``). Bind under a short temp root so the socket-backed tests
    run on macOS — the app's native platform — as well as Linux.
    """
    root = "/tmp" if Path("/tmp").is_dir() else tempfile.gettempdir()
    directory = tempfile.mkdtemp(prefix="chief-", dir=root)
    try:
        yield Path(directory) / "s.sock"
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def store(engine: AsyncEngine) -> MessageStore:
    return MessageStore(make_session_factory(engine))


@pytest.fixture
def cron(engine: AsyncEngine) -> CronService:
    """A cron service over the test database that never fires anything."""
    return CronService(make_session_factory(engine), _nothing_wakes)


async def _nothing_wakes(message: Message) -> None:
    raise AssertionError("nothing wakes in these tests")


@pytest.fixture(scope="session")
def embedder() -> Any:
    """The model2vec static model, loaded once per test session.

    Loading downloads ~30MB of weights on first run then caches them; sharing
    one loaded model keeps every obsidian-memory test well under the 30s
    per-test timeout. Imported lazily so sessions that touch no memory test
    never pay for it.
    """
    from model2vec import StaticModel

    return StaticModel.from_pretrained("minishlab/potion-base-8M")


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A throwaway copy of the fixture Obsidian vault, safe to mutate."""
    destination = tmp_path / "vault"
    shutil.copytree(_FIXTURE_VAULT, destination)
    return destination


@pytest.fixture(autouse=True)
def _plain_message_content(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Build transcript messages without an arrival stamp, keeping the clock out
    of every exact-message assertion; opt back in with
    ``@pytest.mark.timestamps`` (``tests/agent/test_timestamps.py`` runs them all so).

    Every user and tool message is built by ``chief.agent.timestamps``, which
    adds the stamp through one function — patched here at its definition, so no
    call site needs to be listed and a new one is covered the day it appears.
    """
    if request.node.get_closest_marker("timestamps"):
        return
    monkeypatch.setattr(
        "chief.agent.timestamps.stamped",
        lambda message, at=None, read=None: message,
    )
