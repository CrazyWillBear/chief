"""The config schema: every key the daemon knows, as one typed dataclass.

Models ship with exactly one role — ``default``. The agent invents further
roles via self-config; core never hardcodes any (``downgrade``, ``classifier``
and ``classifier_backup`` are honored when present, never required).

A default is written here and nowhere else: :func:`chief.config.load.load_config`
validates only the keys config.yaml actually sets (pydantic, against these
annotations) and leaves the rest to the dataclass (see docs/CONFIG.md).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from chief.home import code_dir
from chief.permissions import Permissions
from chief.policy import DEFAULT_CHANNEL_DEFAULTS, StreamPolicy

# Load-time constraints; a ``Config(...)`` built in code is not checked.
# Foot-guns, so rejected at boot: for compaction.ratio, 0 fires compaction
# every turn and >1 silently disables it; for typesafe.screen_threshold, 0
# flags everything and >1 nothing.
Ratio = Annotated[float, Field(gt=0, le=1)]
# 0 would mean "no subagent may run" or "warn on every message" — never what a
# typo meant — and a bool, float or string is refused rather than truncated.
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
# Zero is meaningful where it means "off" (the compaction.idle_* keys).
NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]
# Strict, so a bool or a string is not read as a share.
Share = Annotated[float, Field(strict=True, gt=0, le=1)]


class ConfigError(ValueError):
    """A config.yaml value is the wrong shape and can't be coerced.

    Raised instead of letting a bad value crash deep in the boot path with an
    opaque ``TypeError``.
    """

    def __init__(self, message: str, rejected: str = "") -> None:
        """Keep the message, and in ``rejected`` what of it quotes no value."""
        super().__init__(message)
        self.rejected = rejected


@dataclass(frozen=True)
class BackendSpec:
    """A named provider backend: an endpoint, its wire ``kind``, and its key.

    ``kind`` is ``openai`` (any OpenAI-compatible endpoint: OpenRouter, a local
    proxy) or ``anthropic`` (the native Messages API; ``base_url`` defaults to
    Anthropic's). ``api_key`` is resolved AT LOAD from ``api_key_env`` (an env
    var name) then ``api_key_secret`` (a filename under ``secrets/``) — mirroring
    how ``openrouter_api_key`` resolves. No inline keys ever live in the yaml.
    ``key_source`` names where the key was read from, empty with none.
    """

    base_url: str
    api_key: str = field(repr=False)
    kind: str = "openai"
    key_source: str = field(default="", compare=False)


#: An alias's ``effort`` / ``temperature`` value meaning "never send it".
OFF = "off"
#: Where updates come from: the repo ``bootstrap.sh`` clones.
DEFAULT_PACKAGES_REPO = "https://github.com/CrazyWillBear/chief-packages"
DEFAULT_UPDATE_SOURCE = "https://github.com/CrazyWillBear/chief.git"


@dataclass(frozen=True)
class AliasSpec:
    """A typed model name mapped onto ``(backend, real model id)`` for routing.

    ``effort`` is the model's default reasoning effort, passed to the provider
    unvalidated, or :data:`OFF` to never send one; None leaves it to the
    shipped default. ``temperature`` False never sends ``models.temperature``.
    """

    backend: str
    model: str
    effort: str | None = None
    temperature: bool = True

    def renames(self, name: str) -> bool:
        """Whether ``name`` stands for something else, not only its own settings."""
        return (self.backend, self.model) != ("default", name)


@dataclass(frozen=True)
class ProfileSpec:
    """One ``model_profiles`` entry: how a chat on it runs.

    ``effort`` None leaves it to the default profile; ``autocompact`` is tokens,
    a share of the window, or 0 for the default profile's.
    """

    model: str
    effort: str | None = None
    autocompact: int | float = 0


#: Where a chat is compacted when nothing sets it.
DEFAULT_LIMIT_TOKENS = 300_000

#: The profile made of the keys that came before profiles.
FIRST_PROFILE = "Everyday"


@dataclass(frozen=True)
class ClassifierSettings:
    """One classifier's own settings from ``classifiers``, which beat its file.

    ``thresholds`` replaces the named checks' thresholds; None or empty leaves the
    file's. ``threshold`` is only the injection screen's: how sure it must be before
    it withholds text. ``model`` beats the file's ``model:``.
    """

    model: str | None = None
    threshold: float | None = None
    thresholds: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class AlwaysScope:
    """What one tool's "always" rule records besides its name.

    Either the named arguments, or the value the package ``hook``'s scope hook
    reads at call time.
    """

    args: tuple[str, ...] = ()
    hook: str = ""


# The built-in permission group a chat with other people takes when it names none;
# config's tool_profiles may redefine it, but then it needs an allow.
TEXTING = "texting"
# The built-in group an owner's chat takes when it names none: every tool, unless
# config's tool_profiles redefines it, which also needs an allow.
FULL = "full"


@dataclass(frozen=True)
class ToolProfile:
    """A permission group (``tool_profiles``): allow and deny globs.

    ``permissions`` counts only for a chat that names the group.
    """

    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    permissions: Permissions = Permissions()

    @property
    def for_subagents(self) -> bool:
        """Whether it gives a chat nothing, and a subagent all it doesn't deny.

        A group without an ``allow`` does, unless it holds nothing but permissions:
        that one is for chats, and gives a subagent no tool.
        """
        return not self.allow and (bool(self.deny) or not self.permissions.entries())

    @property
    def subagent_allow(self) -> tuple[str, ...]:
        """What a subagent is let into, before ``deny`` subtracts."""
        return ("*",) if self.for_subagents else self.allow


@dataclass(frozen=True)
class Config:
    """Runtime configuration for the daemon."""

    models: dict[str, str] = field(
        default_factory=lambda: {"default": "qwen/qwen3-coder"}
    )
    temperature: float = 0.0
    # The named setups a chat can run on, and the default one's name. Where there
    # are any, ``models.default``, ``default_effort`` and ``compaction_limit`` hold
    # the default profile's values, whatever config.yaml says under those keys.
    model_profiles: dict[str, ProfileSpec] = field(default_factory=dict)
    default_profile: str = ""
    # What was wrong with the profiles; the loader fills it, not a config key.
    profile_notices: tuple[str, ...] = ()
    # The effort of the default profile; None leaves it to the model's alias
    # (chief.agent.model_defaults has the whole order).
    default_effort: str | None = None
    # Each classifier's own settings by name, from ``classifiers.<name>``; they beat
    # its file's ``model:`` and thresholds (chief.classifier_models has the order).
    classifiers: dict[str, ClassifierSettings] = field(default_factory=dict)
    db_path: Path = Path("data/chief.db")
    socket_path: Path = Path("data/chief.sock")
    max_concurrent_sessions: int = 10
    openrouter_api_key: str = field(default="", repr=False)
    # TypeSafe (System One) answers the classifiers whose model is ``jev``.
    # No key = their backup model answers (docs/CONFIG.md).
    typesafe_api_key: str = field(default="", repr=False)
    typesafe_base_url: str = "https://api.typesafe.ai/v1"
    typesafe_model: str = "jev-latest"
    typesafe_screen_threshold: Ratio = 0.85
    typesafe_usd_per_mtok: float = 0.042
    typesafe_timeout_s: float = 10.0
    # Tool-name globs the core tool screen covers (chief.screen.SCREENED_TOOLS).
    typesafe_screen_tools: tuple[str, ...] = ("shell", "spawn_agent", "mcp_*")
    # The OpenAI-compatible endpoint the provider streams from. Defaults to
    # OpenRouter; override to a local proxy (e.g. claude-code-openai-server,
    # which serves a Claude subscription in bare mode) to drive Anthropic via
    # OAuth instead of paying per token. Caveat: such a proxy reports no dollar
    # cost, so budget_cap_usd is inert against it. Set openrouter_api_key to the
    # proxy's bearer (e.g. CCI_API_KEY) — it is sent verbatim as Authorization.
    provider_base_url: str = "https://openrouter.ai/api/v1"
    # Named extra backends and typed-name -> (backend, real model) aliases for
    # per-model routing (see RouterProvider). Empty = the single legacy default
    # backend above.
    provider_backends: dict[str, "BackendSpec"] = field(default_factory=dict)
    provider_aliases: dict[str, "AliasSpec"] = field(default_factory=dict)
    gate_never: tuple[str, ...] = ()
    gate_approved: tuple[str, ...] = ()
    gate_always_ask: tuple[str, ...] = ()
    # Tools whose "always" covers only the same arguments, or the same value of
    # a package's scope hook, instead of every call.
    gate_always_scope: dict[str, AlwaysScope] = field(default_factory=dict)
    # Announce every non-card tool call on the session's own surface, so an
    # approved / "always allow"ed tool stays visible instead of silent.
    gate_announce: bool = True
    budget_cap_usd: float = 0.0
    budget_warn_ratio: float = 0.8
    quiet_hours: str = ""
    web_host: str = "127.0.0.1"
    web_port: int = 8130
    web_password: str = field(default="", repr=False)
    skills_dir: Path = Path("skills")
    agents_dir: Path = Path("agents")
    classifiers_dir: Path = Path("classifiers")
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    packages_dir: Path = code_dir() / "packages"
    packages_repo: str = DEFAULT_PACKAGES_REPO
    shell_timeout_seconds: float = 20.0
    shell_output_limit: int = 30_000
    shell_sandbox: bool = True
    # On top of the built-in login folders (LOGIN_DIRS in tools/shell/sandbox.py),
    # which shell_unblocked_paths opens one by one.
    shell_blocked_paths: tuple[str, ...] = ()
    shell_unblocked_paths: tuple[str, ...] = ()
    shell_network_commands: tuple[str, ...] = ()
    shell_network_errors: tuple[str, ...] = ()
    hooks_timeout_seconds: float = 10.0
    hooks_disabled: tuple[str, ...] = ()
    imessage_enabled: bool = False
    imessage_owner_handles: tuple[str, ...] = ()
    imessage_db_path: Path = field(
        default_factory=lambda: Path.home() / "Library/Messages/chat.db"
    )
    imessage_poll_seconds: float = 2.0
    # The OWNER's chat.db, polled read-only alongside chief's own so monitors
    # on the owner's conversations keep working. A plain statement of reach —
    # the account boundary does not cover this one dataset (docs/SECURITY.md).
    imessage_owner_db_path: Path | None = None
    # Chief's own handles. Its replies land in the owner's store as ordinary
    # is_from_me = 0 rows, so polling both stores without dropping these has
    # chief answer itself in a loop.
    imessage_self_handles: tuple[str, ...] = ()
    # Context compaction: fold old history into a summary note when a thread's
    # transcript nears the model's context window. The threshold is a token
    # limit: the chat's own /autocompact setting, else limit, else ratio
    # if it is set to anything but 0.40, else 300k; capped at 95% of the window
    # and raised to the floor. The window is the thread's *current* model's,
    # resolved per turn (config override -> OpenRouter metadata -> default_window).
    compaction_ratio: Ratio = 0.40
    # For chats without their own limit: tokens, or a share of the window (0.4 is
    # 40%, unlike in ratio); 0 means none is set. Written by /autocompact default.
    compaction_limit: NonNegativeInt | Share = 0
    # What a compaction keeps word for word: the last keep_chat chat messages,
    # capped at keep_recent messages of any kind; kept tool output over
    # trim_tool_tokens is cut to its head and tail.
    compaction_keep_chat: PositiveInt = 10
    compaction_keep_recent: PositiveInt = 20
    compaction_trim_tool_tokens: PositiveInt = 1000
    # The thread's own model writes the note, from this instruction (read fresh
    # each compaction), and is sent it back to trim while it runs over the cap.
    compaction_prompt_file: Path = code_dir() / "prompts" / "compaction.md"
    compaction_note_max_tokens: PositiveInt = 7500
    # Idle compaction: seconds a thread may sit idle before it compacts, off
    # unless a thread (/idle-compact on) or the global setting turns it on.
    # idle_default_s is what "on" sets; idle_global_s covers every thread
    # without a setting of its own, 0 = off (/idle-compact global writes it).
    compaction_idle_default_s: NonNegativeInt = 3600
    compaction_idle_global_s: NonNegativeInt = 0
    compaction_default_window: int = 60_000
    compaction_windows: dict[str, int] = field(default_factory=dict)
    # Threads reaching more than the owner (groups, friends' 1:1s) also compact
    # once their messages alone pass this many tokens; 0 turns it off.
    compaction_message_budget: int = 90_000
    # Per-channel default stream policy (rich for the imessage/web observer
    # surfaces, coarse elsewhere). A session row's own override beats this; see
    # chief.policy.resolve.
    stream_channel_defaults: dict[str, StreamPolicy] = field(
        default_factory=lambda: dict(DEFAULT_CHANNEL_DEFAULTS)
    )
    # What a *scheduled* self-update may do with nobody present: off = manual
    # only, clean-only = apply clean updates and ask on a collision, full =
    # resolve collisions unattended and report afterwards. The owner asking
    # chief directly is always allowed, whatever this says.
    update_autonomy: str = "clean-only"
    # Cron spec for chief's own update schedule ("" = none). Config is the
    # source of truth — chief creates the schedule from this and re-creates it
    # when it is missing — so switching scheduled updates off means clearing
    # this key, not only deleting the schedule.
    update_schedule: str = ""
    # The repo whose ``vX.Y.Z`` tags an update switches to.
    update_source: str = DEFAULT_UPDATE_SOURCE
    # Async subagents (PRD #308): their own turn cap, apart from
    # max_concurrent_sessions so a fan-out can't starve the owner's threads; a
    # slot is held only while a subagent turn runs, never while it sits idle.
    subagents_max_concurrent: PositiveInt = 6
    subagents_idle_timeout_s: PositiveInt = 1800
    # A restart waits this long for running subagents (0: no wait).
    subagents_restart_wait_s: NonNegativeInt = 600
    # Squads: members per squad (going past it asks the owner); their turns'
    # own cap, apart from max_concurrent_sessions; and the subagents a member
    # may run through the shared pool (one member holds at most 3 of it).
    squads_max_members: PositiveInt = 6
    squads_max_concurrent: PositiveInt = 6
    squads_max_subagents: PositiveInt = 6
    # Minutes a member may go without output before its leader is told; 0 is off.
    squads_quiet_minutes: NonNegativeInt = 10
    # Wakes an outside member's mail may make of its leader in an hour, then it waits.
    squads_outside_wakes_per_hour: PositiveInt = 6
    # The owner's permission groups, for chats and subagents (``permission_groups``
    # in an agent file or a spawn); ``readonly`` is built in
    # (chief.subagents.tool_filter).
    tool_profiles: dict[str, ToolProfile] = field(default_factory=dict)
    # Peer messaging loop guard: past this many messages between one pair of
    # sessions inside the rolling window, both sides get a warning (never refused).
    peers_loop_warn_count: PositiveInt = 8
    peers_loop_window_s: PositiveInt = 600

    @property
    def default_model(self) -> str:
        """The model of the ``default`` role."""
        return self.models["default"]

    @property
    def unprofiled_limit(self) -> int | float:
        """What a chat with no limit of its own is compacted at, as set here."""
        if self.compaction_limit:
            return self.compaction_limit
        ratio = self.compaction_ratio
        return DEFAULT_LIMIT_TOKENS if ratio == type(self).compaction_ratio else ratio

    def profiles(self) -> tuple[dict[str, ProfileSpec], str]:
        """The profiles and the default one's name.

        Without any, the default model, effort and limit make up one.
        """
        if self.model_profiles:
            return dict(self.model_profiles), self.default_profile
        spec = ProfileSpec(
            self.default_model, self.default_effort, self.compaction_limit
        )
        return {FIRST_PROFILE: spec}, FIRST_PROFILE
