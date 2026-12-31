"""What loads before a boot of a new release can be reverted stays small."""

import subprocess
import sys

#: An import error in one of these ends every boot before ``check_pending`` counts
#: it, so the box never goes back to the previous release. Keep it short.
BEFORE_THE_UPDATE_CHECK = {
    "chief.config_history",
    "chief.entrypoint",
    "chief.gitrun",
    "chief.handover",
    "chief.home",
    "chief.install",
    "chief.install.checkout",
    "chief.install.releases",
    "chief.install.update",
    "chief.install.update_guard",
    "chief.instance_lock",
    "chief.jsonlog",
    "chief.persistence",
    "chief.persistence.private_files",
    "chief.persistence.state_dir",
    "chief.private_file",
    "chief.restart",
    "chief.restart.controller",
    "chief.restart.inflight",
    "chief.restart.notice",
    "chief.safebin",
}


def test_little_is_imported_before_a_broken_release_can_be_reverted() -> None:
    code = "import sys, chief.entrypoint; print(*sys.modules)"
    loaded = subprocess.run(
        (sys.executable, "-c", code), check=True, capture_output=True, text=True
    ).stdout.split()
    early = {name for name in loaded if name.startswith("chief.")}
    assert early <= BEFORE_THE_UPDATE_CHECK, (
        "import these inside the function that needs them: "
        f"{sorted(early - BEFORE_THE_UPDATE_CHECK)}"
    )
