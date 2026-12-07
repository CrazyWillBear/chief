"""Length caps shared by the recall gate, the injected excerpts and pinned notes."""

# ~4 characters per token is a good-enough budget without a tokenizer.
CHARS_PER_TOKEN = 4


def clip_chars(text: str, limit: int) -> str:
    """Cut text to at most ``limit`` characters, marking the cut with an ellipsis.

    Args:
        text: The text to cap.
        limit: Maximum characters kept before the ellipsis; negative counts as 0.

    Returns:
        The text unchanged when it fits, else its head plus ``…``.
    """
    limit = max(0, limit)
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def clip_tokens(text: str, limit: int) -> str:
    """Cut text to roughly ``limit`` tokens.

    Args:
        text: The text to cap.
        limit: Token budget.

    Returns:
        The text capped by :func:`clip_chars` at four characters per token.
    """
    return clip_chars(text, limit * CHARS_PER_TOKEN)
