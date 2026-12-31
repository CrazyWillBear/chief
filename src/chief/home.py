"""The two directories chief is made of: the code checkout and the instance.

The instance (config, secrets, data, skills, agents, classifiers) lives in
``~/.chief``, or ``CHIEF_HOME``. Every ``chief`` process enters it first, so
instance paths stay relative; only code-owned files are anchored to the
checkout.
"""

import hashlib
import os
from collections.abc import Mapping
from pathlib import Path

HOME_ENV = "CHIEF_HOME"
#: The instance directory's name under the home of the account chief runs as.
INSTANCE_DIRNAME = ".chief"


def chief_home(environ: Mapping[str, str] = os.environ) -> Path:
    """Locate the instance directory.

    Args:
        environ: The environment naming it.

    Returns:
        ``CHIEF_HOME`` when set, else ``~/.chief``, as an absolute path.
    """
    return (
        Path(environ.get(HOME_ENV) or f"~/{INSTANCE_DIRNAME}").expanduser().absolute()
    )


def instance_id(home: Path) -> str:
    """Name an instance without saying where it is, to tell two on one machine apart.

    Args:
        home: The instance directory.

    Returns:
        A short hash of its real path.
    """
    return hashlib.sha256(str(home.resolve()).encode()).hexdigest()[:16]


def code_dir() -> Path:
    """Locate the checkout chief runs from."""
    return Path(__file__).resolve().parents[2]


def enter_home() -> Path:
    """Make the instance directory this process's working directory.

    Child processes inherit ``CHIEF_HOME``, and ``CHIEF_CODE`` to name the
    checkout in ``uv run --project "$CHIEF_CODE" …``. Not ``UV_PROJECT``: that
    would repoint ``uv`` in every other project chief works in.

    Returns:
        The instance directory, created if missing.
    """
    home = chief_home()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chdir(home)
    os.environ[HOME_ENV] = str(home)
    os.environ["CHIEF_CODE"] = str(code_dir())
    return home
