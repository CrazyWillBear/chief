"""The gate's code-enforced lists: which tools are never, approved or asked."""

from dataclasses import dataclass, field
from enum import Enum

from chief.gate_rules import CoreRules


class Decision(Enum):
    """What the gate does with a tool call."""

    NEVER = "never"
    APPROVED = "approved"
    ASK = "ask"


# Approved by core itself, not by config: the login tools only ever hand the owner
# a link or take back what the owner pasted, so a card would put a prompt in front
# of a flow the owner has already started; a withdrawal only cancels chief's own
# request; the owner asked for ``rollback`` without a card (#360); ``update``
# takes no argument and only switches to the configured source's tags (#363).
# ``never`` still wins.
CORE_APPROVED: frozenset[str] = frozenset(
    {
        "server_login",
        "server_login_complete",
        "withdraw_approval",
        "rollback",
        "update",
    }
)


@dataclass
class GatePolicy:
    """The code-enforced lists and core rules; anything they don't settle asks.

    ``approved`` is a live set — an "always allow" answer adds to it so the
    tool stops asking for the rest of the process (and is persisted so it
    survives a restart). A ``"*"`` entry in ``approved`` matches every tool
    name (the config-driven "all tools" switch); ``never`` still takes
    precedence over it.
    """

    never: frozenset[str] = frozenset()
    approved: set[str] = field(default_factory=set)
    rules: CoreRules = field(default_factory=CoreRules)

    def decide(self, tool_name: str) -> Decision:
        """Classify a tool by the lists; ``never`` wins over every approval.

        Args:
            tool_name: Name of the tool being called.

        Returns:
            ``NEVER``, ``APPROVED``, or ``ASK`` when on neither list.
        """
        if tool_name in self.never:
            return Decision.NEVER
        if tool_name in CORE_APPROVED:
            return Decision.APPROVED
        if "*" in self.approved or tool_name in self.approved:
            return Decision.APPROVED
        return Decision.ASK

    def allow_always(self, tool_name: str) -> None:
        """Add a tool to the approved set for the rest of the process.

        Args:
            tool_name: Tool the owner chose to stop being asked about.
        """
        self.approved.add(tool_name)
