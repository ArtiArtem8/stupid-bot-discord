"""Resolve each member's birthday calendar from personal and server timezones."""

from collections.abc import Collection
from datetime import datetime
from zoneinfo import ZoneInfo

from stupidbot.features.preferences.models import PreferenceScope
from stupidbot.features.preferences.repository import PreferencesRepository
from stupidbot.i18n.discord import fallback_timezone


def birthday_timezone(override: str | None) -> ZoneInfo:
    """Resolve the selected override or the installation calendar."""
    return fallback_timezone() if override is None else ZoneInfo(override)


async def member_local_times(
    preferences: PreferencesRepository,
    guild_id: int,
    user_ids: Collection[int],
    now: datetime,
) -> dict[int, datetime]:
    """Return the aware instant ``now`` in each member's timezone.

    A personal override wins; otherwise the server override, then the
    installation fallback applies. Read failures propagate, so callers never
    act on a guessed calendar. Reject naive input before reading preferences.
    """
    if now.utcoffset() is None:
        raise ValueError("Birthday checks require a timezone-aware instant")
    server = await preferences.get(PreferenceScope.GUILD, guild_id)
    server_zone = birthday_timezone(server.timezone)
    personal = await preferences.user_timezones(user_ids)
    return {
        user_id: now.astimezone(
            birthday_timezone(personal[user_id]) if user_id in personal else server_zone
        )
        for user_id in user_ids
    }
