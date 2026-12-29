"""Which of the owner's directories may be granted to chief, and how."""

import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from chief.install import account_ask, account_setup, grant_check
from chief.install.account import grant_steps
from chief.install.account_ask import Answers, ask
from chief.install.account_setup import setup_account
from chief.install.grant_check import grant_reason
from chief.install.wizard_io import WizardIO


def _grant_io(*answers: str, said: list[str] | None = None) -> WizardIO:
    """Answers "no browser", then the two directory questions."""
    prompts = iter(["n", *answers])
    return WizardIO(
        prompt=lambda _: next(prompts),
        prompt_secret=lambda _: "",
        say=(said.append if said is not None else lambda _: None),
    )


def _ask(io: WizardIO, *, home: Path, tree: Path | None = None) -> Answers:
    return ask(
        io, platform="linux", owner="owner", home=home, tree=tree, recorded="chief"
    )


@pytest.fixture
def home(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """An owner-only home whose ancestors are made to LOOK like the caller's
    and closed to others (their mode, owner and ACLs are faked; a grant is
    refused under anything else). Only the home and below are real."""
    assert request.config.cache is not None
    base = request.config.cache.mkdir("grant-homes")
    made = Path(tempfile.mkdtemp(dir=base)).resolve()
    if hasattr(os, "listxattr"):
        # The machine's own directories above the home may carry an ACL (a CI
        # runner's /home does), which is not what any test here is about.
        real: Callable[..., list[str]] = os.listxattr  # type: ignore[attr-defined, unused-ignore]

        def listxattr(path: Any, *args: Any, **kwargs: Any) -> list[str]:
            if Path(path) in made.parents:
                return []
            return real(path, *args, **kwargs)

        monkeypatch.setattr(os, "listxattr", listxattr)
    # Likewise their modes: a dedicated box's checkout is group-writable, and
    # the pytest cache lives inside it.
    # Only mode and owner: each keeps its own inode, which the overlap check
    # compares.
    real_stat = os.stat
    mine = real_stat(made)

    def stat_(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        info = real_stat(path, *args, **kwargs)
        if isinstance(path, (str, Path)) and Path(path) in made.parents:
            fields = list(info[:10])
            fields[0], fields[4] = mine.st_mode, mine.st_uid
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os, "stat", stat_)
    yield made
    shutil.rmtree(made, ignore_errors=True)


def test_grants_overlap_by_identity_not_spelling(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On macOS's case-insensitive disk `Projects` and `projects/app` are one
    tree that resolve() leaves spelled two ways. Linux cannot spell one
    directory two ways, so the shared inode is faked on stat alone."""
    (home / "Projects").mkdir()
    (home / "projects" / "app").mkdir(parents=True)
    real_stat = os.stat

    def stat_(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(path) == home / "Projects":
            path = home / "projects"
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_)
    read, write = str(home / "Projects"), str(home / "projects" / "app")
    answers = _ask(_grant_io(read, write), home=home)
    assert (answers.read, answers.write) == ((home / "Projects",), ())


def test_grants_overlap_on_a_case_insensitive_disk(home: Path) -> None:
    (home / "Projects" / "app").mkdir(parents=True)
    if not (home / "projects").exists():
        pytest.skip("this filesystem tells Projects and projects apart")
    read, write = str(home / "Projects"), str(home / "projects" / "app")
    answers = _ask(_grant_io(read, write), home=home)
    assert (answers.read, answers.write) == ((home / "Projects",), ())


@pytest.mark.parametrize("grant", ["code", "code/chief", "code/chief/data"])
def test_a_grant_overlapping_the_install_tree_is_refused(
    home: Path, grant: str
) -> None:
    """Root opens the tree to chief during the account steps; a grant walking
    it after that walks a tree chief can already write."""
    tree = home / "code" / "chief"
    (tree / "data").mkdir(parents=True)
    said: list[str] = []
    answers = _ask(_grant_io(str(home / grant), "", said=said), home=home, tree=tree)
    assert answers.read == ()
    assert any(str(tree) in m for m in said)


def test_a_symlinked_install_tree_is_resolved_before_the_questions(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """install.sh passes the checkout as the shell spelled it; reached through a
    symlink, its real parents are not the link's parents."""
    real = home / "src" / "chief"
    real.mkdir(parents=True)
    (home / "chief-link").symlink_to(real)
    asked: list[Path] = []

    def ask_(io: WizardIO, *, tree: Path, **_: Any) -> Answers:
        asked.append(tree)
        raise RuntimeError("asked")

    monkeypatch.setattr(account_setup, "ask", ask_)
    with pytest.raises(RuntimeError, match="asked"):
        setup_account(
            platform="linux",
            owner="owner",
            home=home,
            io=WizardIO(),
            interactive=True,
            tree=home / "chief-link",
        )
    assert asked == [real]


@pytest.mark.parametrize(
    ("read", "write", "granted"),
    [
        ("notes notes", "", (("notes",), ())),  # the same path twice
        ("notes notes/sub", "", (("notes",), ())),  # nested in one list
        ("notes/sub notes", "", (("notes/sub",), ())),  # outer one second
        ("notes", "notes/sub", (("notes",), ())),  # nested across the lists
        ("notes", "notes", (("notes",), ())),  # one path, both modes
    ],
)
def test_overlapping_grants_are_refused_naming_both_paths(
    home: Path, read: str, write: str, granted: tuple[tuple[str, ...], ...]
) -> None:
    """Each grant's ordering only holds inside its own tree: another grant's
    g+w pass over the same directories would open them to chief before this
    one's chgrp and setgid walk them."""
    (home / "notes" / "sub").mkdir(parents=True)

    def typed(answer: str) -> str:
        return " ".join(str(home / p) for p in answer.split())

    said: list[str] = []
    answers = _ask(_grant_io(typed(read), typed(write), said=said), home=home)
    assert (answers.read, answers.write) == tuple(
        tuple(home / p for p in paths) for paths in granted
    )
    refusals = [m for m in said if "overlaps" in m]
    assert len(refusals) == 1
    assert "grant only the outer one" in refusals[0]


def test_a_symlinked_grant_names_the_directory_that_was_checked(home: Path) -> None:
    """chgrp -R and chmod -R treat a symlink argument differently on each OS,
    so the command run (and shown) must be the resolved path the check saw."""
    notes = home / "notes"
    notes.mkdir()
    (home / "link").symlink_to(notes)
    assert _ask(_grant_io(str(home / "link"), ""), home=home).read == (notes,)


def test_the_path_checked_is_the_path_planned(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolved once: a second resolution could land somewhere the check never
    looked if a link on the way changed in between."""
    (home / "notes").mkdir()
    checked: list[Path] = []

    def spy(path: Path, _home: Path) -> None:
        checked.append(path)

    monkeypatch.setattr(account_ask, "grant_reason", spy)
    planned = _ask(_grant_io(str(home / "notes"), ""), home=home).read
    assert len(planned) == 1 and planned[0] is checked[0]


def test_a_grant_under_a_directory_others_can_write_is_refused(home: Path) -> None:
    """Whoever can write a directory on the path can swap the rest of it for a
    symlink between the check and the chgrp."""
    shared = home / "shared"
    (shared / "notes").mkdir(parents=True)
    shared.chmod(0o777)
    assert grant_reason(shared / "notes", home) is not None


def test_a_grant_under_a_sticky_directory_is_refused(home: Path) -> None:
    """Sticky stops others replacing our entries, not putting their own target
    there — and a chief-made target is chief's to fill with hard links."""
    shared = home / "shared"
    (shared / "notes").mkdir(parents=True)
    shared.chmod(0o1777)
    assert grant_reason(shared / "notes", home) is not None


def test_a_hard_link_to_a_file_outside_the_grant_is_refused(home: Path) -> None:
    """Chief can link an outside file into a tree it once could write; a later
    read grant would then hand chief that file. Mode does not matter."""
    notes = home / "notes"
    notes.mkdir()
    (home / "token").write_text("secret")
    os.link(home / "token", notes / "x")
    reason = grant_reason(notes, home)
    assert reason is not None and str(notes / "x") in reason


def test_hard_links_wholly_inside_the_grant_pass(home: Path) -> None:
    """Two clones inside one grant share objects; that reaches nothing outside."""
    notes = home / "notes"
    (notes / "sub").mkdir(parents=True)
    (notes / "a.txt").write_text("a")
    os.link(notes / "a.txt", notes / "sub" / "b.txt")
    assert grant_reason(notes, home) is None


def test_a_symlink_out_of_a_grant_is_not_refused(home: Path) -> None:
    """chgrp -R, chmod -R and find never follow a link met while walking, so a
    virtualenv's links out of the tree are harmless."""
    notes, elsewhere = home / "notes", home / "elsewhere"
    notes.mkdir()
    elsewhere.mkdir()
    (notes / "out").symlink_to(elsewhere)
    assert grant_reason(notes, home) is None


def test_a_file_others_can_write_is_refused_with_the_fix(home: Path) -> None:
    """chmod g+rX never removes a write bit, so a group-writable script under a
    read grant becomes chief-writable once chgrp hands chief the group."""
    notes = home / "notes"
    notes.mkdir()
    (notes / "run.sh").write_text("x")
    (notes / "run.sh").chmod(0o775)
    reason = grant_reason(notes, home)
    assert reason is not None and f"chmod go-w {notes / 'run.sh'}" in reason


def test_a_fifo_inside_a_grant_is_refused(home: Path) -> None:
    notes = home / "notes"
    notes.mkdir()
    os.mkfifo(notes / "pipe", 0o600)
    reason = grant_reason(notes, home)
    assert reason is not None and str(notes / "pipe") in reason


def test_an_unlistable_tree_is_refused_not_approved(home: Path) -> None:
    """os.walk drops a directory it cannot list without a word, which used to
    pass the whole tree unchecked."""
    notes = home / "notes"
    notes.mkdir()
    notes.chmod(0o333)
    try:
        reason = grant_reason(notes, home)
    finally:
        notes.chmod(0o755)
    assert reason is not None and str(notes) in reason


def test_an_entry_vanishing_mid_walk_is_a_refusal_not_a_crash(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = home / "notes"
    notes.mkdir()
    (notes / "gone").write_text("x")
    real_lstat = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(path).name == "gone":
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    reason = grant_reason(notes, home)
    assert reason is not None and str(notes / "gone") in reason


@pytest.mark.skipif(not hasattr(os, "listxattr"), reason="no xattrs to read here")
def test_a_posix_acl_inside_a_grant_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ACL can hand others write access that the mode bits never show."""
    notes = home / "notes"
    notes.mkdir()
    (notes / "shared.txt").write_text("x")
    real: Callable[..., list[str]] = os.listxattr  # type: ignore[attr-defined, unused-ignore]

    def listxattr(path: Any, *args: Any, **kwargs: Any) -> list[str]:
        if Path(path).name == "shared.txt":
            return ["system.posix_acl_access"]
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "listxattr", listxattr)
    reason = grant_reason(notes, home)
    # chmod cannot clear an ACL, so the advice must be setfacl, not chmod.
    assert reason is not None and f"setfacl -b {notes / 'shared.txt'}" in reason


@pytest.mark.skipif(not hasattr(os, "listxattr"), reason="no xattrs to read here")
def test_a_posix_acl_above_a_grant_is_refused_with_setfacl(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = home / "notes"
    notes.mkdir()
    real: Callable[..., list[str]] = os.listxattr  # type: ignore[attr-defined, unused-ignore]

    def listxattr(path: Any, *args: Any, **kwargs: Any) -> list[str]:
        if Path(path) == home:
            return ["system.posix_acl_default"]
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "listxattr", listxattr)
    reason = grant_reason(notes, home)
    assert reason is not None and f"setfacl -b {home}" in reason


def test_a_write_grant_opens_nothing_to_chief_before_its_subtree_is_done() -> None:
    """chmod follows a symlink named as its argument, so a directory must not
    turn chief-writable while root still has paths under it to visit: group
    first, setgid while nothing is writable, then g+w bottom-up."""
    steps = grant_steps(read=[Path("/h/r")], write=[Path("/h/w")])
    assert [" ".join(s.command()) for s in steps] == [
        "sudo chgrp -R -P -h chief /h/r",
        "sudo chmod -R g+rX /h/r",
        "sudo chgrp -R -P -h chief /h/w",
        "sudo find /h/w -type d -exec chmod g+s {} +",
        "sudo find /h/w -depth ! -type l -exec chmod g+rwX {} +",
    ]


def test_an_entry_someone_else_owns_inside_a_grant_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file chief made inside a tree it can write would be chief's; tests
    cannot chown, so its owner is faked on lstat alone."""
    notes = home / "notes"
    notes.mkdir()
    (notes / "planted").write_text("x")
    real_lstat = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        info = real_lstat(path, *args, **kwargs)
        if Path(path).name != "planted":
            return info
        fields = list(info[:10])
        fields[4] = os.getuid() + 1  # st_uid
        return os.stat_result(fields)

    monkeypatch.setattr(os, "lstat", lstat)
    reason = grant_reason(notes, home)
    assert reason is not None and str(notes / "planted") in reason


def test_a_regrant_of_a_tree_chief_can_already_write_is_refused(home: Path) -> None:
    """An earlier write grant leaves the tree group-writable: chief can plant a
    link after the check and before the chgrp, so no check can clear it."""
    notes = home / "notes"
    (notes / "sub").mkdir(parents=True)
    (notes / "sub").chmod(0o2775)
    reason = grant_reason(notes, home)
    assert reason is not None and "chmod -R go-w" in reason


def test_a_tree_too_large_to_check_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = home / "notes"
    notes.mkdir()
    for n in range(3):
        (notes / f"{n}.txt").write_text("x")
    monkeypatch.setattr(grant_check, "MAX_GRANT_ENTRIES", 2)
    reason = grant_reason(notes, home)
    assert reason is not None and "smaller" in reason


def test_a_grant_that_reaches_past_the_home_root_is_refused(home: Path) -> None:
    """`grant_reason` backs a promise made in docs/SECURITY.md, and the grant
    it gates is a recursive, irreversible chgrp. `~/..` resolves to the home's
    parent — every account on the box. A typo'd path is refused here rather
    than failing its step after the account and tree steps have landed."""
    (home / "notes").mkdir()
    refused = (
        home / "..",  # resolves to the parent of every account on the box
        home,
        Path("/"),
        Path("notes"),  # relative
        home / "nope",  # a typo, whose chgrp would abort the plan mid-flight
        Path("/etc"),  # group-write on sudoers/shadow is root, not a grant
    )
    for path in refused:
        assert grant_reason(path, home) is not None, path
    assert grant_reason(home / "notes", home) is None
