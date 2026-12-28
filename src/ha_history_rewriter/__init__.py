from .backup import UnsupportedStatisticError, UnsupportedVersionError, export_statistic, restore
from .reader import HomeAssistantError, UnknownStatisticError

__all__ = [
    "AuthenticationError",
    "HomeAssistantClient",
    "HomeAssistantError",
    "UnknownStatisticError",
    "UnsupportedStatisticError",
    "UnsupportedVersionError",
    "export_statistic",
    "restore",
]


def __getattr__(name: str):
    """Loads the client only when it's asked for: planning works without its websockets dependency."""
    if name in ("AuthenticationError", "HomeAssistantClient"):
        from . import client

        return getattr(client, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
