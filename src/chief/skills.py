"""Skills: the public SKILL.md convention with progressive disclosure.

A skill is a directory holding a SKILL.md (YAML frontmatter: name,
description; body: the instructions). The system message's skills section
carries only the one-liners; the agent pulls a skill's full body via the
load_skill tool.
"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from chief import frontmatter
from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolRegistry

logger = logging.getLogger(__name__)

# How often the poller checks the skills directory for a changed SKILL.md.
SKILLS_POLL_SECONDS = 5.0


def _skill_files(root: Path) -> list[Path]:
    """List every ``<dir>/SKILL.md`` under ``root``, matched case-insensitively."""
    # ``Path.glob`` is case-sensitive on Linux, so a stray ``skill.md`` that loads
    # on a Mac would silently vanish in production. Match on the lowered name so
    # the filesystem's case-sensitivity never decides whether a skill exists.
    return sorted(
        path for path in root.glob("*/*.md") if path.name.lower() == "skill.md"
    )


@dataclass(frozen=True)
class Skill:
    """One skill: its name, one-line description, and SKILL.md path."""

    name: str
    description: str
    path: Path

    def body(self) -> str:
        """Read the skill's full SKILL.md.

        Returns:
            The file's text, frontmatter included.
        """
        return self.path.read_text()


class SkillLibrary:
    """Scans skill directories and serves names, one-liners, and bodies."""

    def __init__(self, root: Path) -> None:
        """Point the library at a skills directory.

        Args:
            root: Directory whose subdirectories each hold a SKILL.md.
        """
        self._root = root
        # What the cached index was built from; None until the first refresh.
        self._fingerprint: dict[Path, tuple[int, int]] | None = None
        self._index = ""

    def scan(self) -> list[Skill]:
        """Parse every skill under the directory.

        Returns:
            The skills, sorted by path; files without frontmatter are skipped.
        """
        skills = []
        for skill_file in _skill_files(self._root):
            skill = _parse(skill_file)
            if skill is not None:
                skills.append(skill)
        return skills

    def get(self, name: str) -> Skill | None:
        """Look up a skill by name.

        Args:
            name: The skill's name.

        Returns:
            The skill, or None when none has that name.
        """
        return next((s for s in self.scan() if s.name == name), None)

    def prompt_lines(self) -> str:
        """Build the progressive-disclosure index for the ``<skills>`` section.

        The section's intro line carries the instructions for using it, so this
        is only the bare index. It reads the cache that :meth:`refresh` keeps,
        filling it on the first call.

        Returns:
            One ``- name: description`` line per skill, joined by newlines, or
            an empty string when there are none.
        """
        if self._fingerprint is None:
            self.refresh()
        return self._index

    def refresh(self) -> bool:
        """Rebuild the cached index if any SKILL.md was added, edited or removed.

        Returns:
            True when the index was rebuilt, False when nothing changed.
        """
        # ponytail: a ~5 s stat poll is the ceiling: a new skill can take up to
        # one interval to show, and every pass stats each SKILL.md. A filesystem
        # watcher (watchdog) can replace the poll behind this "changed since last
        # check" call without touching callers.
        fingerprint = self._stat_files()
        if fingerprint == self._fingerprint:
            return False
        # Build before assigning, so a render that raises leaves the change unconsumed.
        index = self._render()
        self._fingerprint = fingerprint
        self._index = index
        return True

    def _stat_files(self) -> dict[Path, tuple[int, int]]:
        """Stat every SKILL.md by path, as ``(mtime_ns, size)``."""
        stats: dict[Path, tuple[int, int]] = {}
        for skill_file in _skill_files(self._root):
            try:
                info = skill_file.stat()
            except OSError:
                # Removed since the glob; the next pass no longer lists it.
                continue
            stats[skill_file] = (info.st_mtime_ns, info.st_size)
        return stats

    def _render(self) -> str:
        return "\n".join(f"- {s.name}: {s.description}" for s in self.scan())


class SkillsPoller:
    """Refreshes a shared SkillLibrary on a timer, so new skills need no restart."""

    def __init__(self, library: SkillLibrary, interval: float | None = None) -> None:
        """Set up the poller; nothing runs until :meth:`start`.

        Args:
            library: The library whose cached index each pass refreshes.
            interval: Seconds between passes; ``SKILLS_POLL_SECONDS`` when omitted.
        """
        self._library = library
        self._interval = SKILLS_POLL_SECONDS if interval is None else interval
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the loop."""
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Cancel the loop and wait for it to end."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                self._library.refresh()
            except Exception:
                # Keep the last good index and try again on the next pass.
                logger.exception("skills refresh failed; keeping the last index")
            await asyncio.sleep(self._interval)


def validate(root: Path) -> list[str]:
    """Check the well-formedness of every SKILL.md under a directory.

    Args:
        root: Directory whose subdirectories each hold a SKILL.md.

    Returns:
        One message per problem; empty means each SKILL.md has YAML frontmatter
        with a non-empty name and description, plus a non-empty body.
    """
    # The done-check calls this, so a bogus write (a placeholder ``...`` body,
    # missing metadata) fails it rather than being merged (#186).
    problems: list[str] = []
    for skill_file in _skill_files(root):
        problems.extend(_validate_skill(skill_file))
    return problems


def _validate_skill(skill_file: Path) -> list[str]:
    try:
        meta, body = frontmatter.parse(skill_file.read_text())
    except frontmatter.FrontmatterError as exc:
        return [f"{skill_file}: {exc}"]
    return frontmatter.common_problems(skill_file, meta, body)


def _parse(skill_file: Path) -> Skill | None:
    try:
        meta, _ = frontmatter.parse(skill_file.read_text())
    except (frontmatter.FrontmatterError, OSError, UnicodeDecodeError) as exc:
        # Unreadable is skipped like malformed: one bad file must not blank the index.
        logger.warning("skill %s: %s; skipping", skill_file, exc)
        return None
    name = str(meta.get("name") or skill_file.parent.name)
    description = str(meta.get("description") or "").strip()
    return Skill(name=name, description=description, path=skill_file)


LOAD_SKILL = "load_skill"

_LOAD_SPEC = ToolSpec(
    name=LOAD_SKILL,
    description="Load a skill's full instructions by name.",
    parameters={
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    },
    read_only=True,
)


def register_skill_tools(registry: ToolRegistry, library: SkillLibrary) -> None:
    """Expose load_skill backed by the library.

    Args:
        registry: Registry the tool is added to.
        library: Source of the skill bodies.
    """

    async def load_skill(name: str) -> str:
        skill = library.get(name)
        if skill is None:
            return f"error: no skill named '{name}'"
        return skill.body()

    registry.register(Tool(_LOAD_SPEC, load_skill))
