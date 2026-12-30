"""Native tool infrastructure: the registry seam plus the always-on tool set.

The registry interface (`Tool`, `ToolRegistry`, `ToolContext`, `ToolDispatcher`,
`ToolHandler`, `NeedsNetwork`, `SentText`) is re-exported here so callers import
from `chief.tools` rather than reaching into `chief.tools.registry`.
"""

from chief.tools.registry import (
    FilteredDispatcher,
    NeedsNetwork,
    OfferScope,
    SentText,
    Tool,
    ToolContext,
    ToolDispatcher,
    ToolHandler,
    ToolRegistry,
    matches,
)

__all__ = [
    "FilteredDispatcher",
    "NeedsNetwork",
    "OfferScope",
    "SentText",
    "Tool",
    "ToolContext",
    "ToolDispatcher",
    "ToolHandler",
    "ToolRegistry",
    "matches",
]
