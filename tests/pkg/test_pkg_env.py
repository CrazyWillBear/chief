"""Per-package Python environments: a real, offline ``uv sync`` of a test package."""

import base64
import hashlib
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from chief.home import code_dir
from chief.pkg import PackageLibrary, dep_importable, env
from chief.pkg.cli import verify_install

pytestmark = pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")


@pytest.fixture(autouse=True)
def _offline_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "cache"))


def _wheel(directory: Path) -> Path:
    """Hand-write a one-module wheel, so no index or build backend is needed."""
    info = "demo_dep-0.1.dist-info"
    files = {
        "demo_dep/__init__.py": "VALUE = 42\n",
        f"{info}/METADATA": "Metadata-Version: 2.1\nName: demo-dep\nVersion: 0.1\n",
        f"{info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ),
    }
    record = []
    for name, text in files.items():
        data = text.encode()
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
        record.append(f"{name},sha256={digest.decode()},{len(data)}")
    record.append(f"{info}/RECORD,,")
    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / "demo_dep-0.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
        archive.writestr(f"{info}/RECORD", "\n".join(record) + "\n")
    return wheel


def _package(tmp_path: Path) -> Path:
    wheels = _wheel(tmp_path / "wheels").parent
    pkg = tmp_path / "pkgs" / "demodep"
    (pkg / "scripts").mkdir(parents=True)
    (pkg / "manifest.yaml").write_text(
        "name: demodep\ndescription: d\npython_deps: [demo_dep]\n"
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "demodep-env"\nversion = "0"\n'
        'requires-python = ">=3.12"\ndependencies = ["demo-dep"]\n'
        f'[tool.uv]\nno-index = true\nfind-links = ["{wheels.as_posix()}"]\n'
    )
    (pkg / "scripts" / "show.py").write_text(
        "import demo_dep\n\nprint(demo_dep.VALUE)\n"
    )
    return pkg


def _core_files() -> tuple[bytes, bytes]:
    return (
        (code_dir() / "pyproject.toml").read_bytes(),
        (code_dir() / "uv.lock").read_bytes(),
    )


def test_install_leaves_core_untouched_runs_script_and_uninstall_removes_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _package(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    before = _core_files()
    monkeypatch.chdir(home)

    env.main(["sync", "demodep", str(pkg)])

    assert _core_files() == before
    assert dep_importable("demo_dep") is False
    script = str(pkg / "scripts" / "show.py")
    ran = subprocess.run(
        ["uv", "run", "--offline", "--project", "packages/demodep", "python", script],
        capture_output=True,
        text=True,
        check=True,
    )
    assert ran.stdout.strip() == "42"
    package = PackageLibrary((tmp_path / "pkgs",)).scan()[0]
    problems = verify_install(
        package,
        {"demodep": {"source": "cloned"}},
        {},
        skills_root=tmp_path / "skills",
        secrets_root=tmp_path / "secrets",
    )
    assert not any("python dependency" in p for p in problems)

    env.main(["remove", "demodep"])

    assert not Path("packages/demodep").exists()


@pytest.mark.parametrize("name", ["../x", "a/b", "..", ""])
def test_env_dir_rejects_unsafe_names(name: str) -> None:
    with pytest.raises(ValueError):
        env.env_dir(name)


def test_sync_env_requires_a_pyproject(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        env.sync_env("demodep", tmp_path, root=tmp_path / "envs")


def test_sync_env_reports_a_failed_sync(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("not toml [")
    with pytest.raises(RuntimeError, match="pyproject.toml"):
        env.sync_env("demodep", tmp_path, root=tmp_path / "envs")


def test_main_exits_with_the_message_on_a_missing_pyproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="pyproject.toml"):
        env.main(["sync", "demodep", str(tmp_path)])


def test_remove_env_absent_is_false(tmp_path: Path) -> None:
    assert env.remove_env("demodep", root=tmp_path) is False


def test_env_missing_is_none_without_an_env(tmp_path: Path) -> None:
    assert env.env_missing("demodep", ["yaml"], root=tmp_path) is None
    assert env.env_missing("../x", ["yaml"], root=tmp_path) is None
