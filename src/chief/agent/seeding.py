"""Create a session with its model and effort already chosen."""

from typing import Any

from chief.agent.manager import SessionManager
from chief.provider.model_names import validate_model_name
from chief.provider.sampling import DEFAULT


async def create_seeded(
    manager: SessionManager,
    aliases: frozenset[str],
    thread_key: str,
    channel: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    stream_policy: dict[str, Any] | None = None,
) -> bool:
    """Register a thread, seeding a new one's model and effort.

    Args:
        manager: Creates the session.
        aliases: Configured model aliases ``model`` may name.
        thread_key: Thread to register.
        channel: Channel the thread belongs to.
        model: The model it runs on; None follows the default.
        effort: Its reasoning effort; None or ``default`` follows the model's.
        stream_policy: See :meth:`SessionManager.create`.

    Returns:
        True when the session is new. An existing one keeps its model and effort.

    Raises:
        UnknownModelError: If ``model`` could not run; nothing is created.
    """
    name = None
    if model is not None:
        name = validate_model_name(
            model, aliases=aliases, default_model=manager.default_model
        )
    if not await manager.create(thread_key, channel, stream_policy=stream_policy):
        return False
    if name:
        await manager.set_model(thread_key, channel, name)
    if effort and effort != DEFAULT:
        await manager.set_effort(thread_key, channel, effort)
    manager.announce_created()
    return True
