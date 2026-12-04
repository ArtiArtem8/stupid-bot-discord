"""Project guild-local lifetime progression for the profile cards."""

from collections.abc import Iterable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from stupidbot.features.voice.levels import LevelPolicy
from stupidbot.features.voice.metrics.presence import presence
from stupidbot.features.voice.metrics.xp import VoiceXpPolicy
from stupidbot.features.voice.profile.appearance import LevelAppearancePolicy
from stupidbot.features.voice.profile.model import VoiceProfile
from stupidbot.features.voice.scope import TimeRange, VoiceScope, history_start
from stupidbot.features.voice.timeline import VoiceTimeline


def build_profile(
    timeline: VoiceTimeline,
    user_id: int,
    guild_id: int,
    timezone_label: str,
    *,
    as_of: datetime | None = None,
) -> VoiceProfile:
    """Calculate presence and XP through the requested publication cutoff."""
    scope = _lifetime_scope(timeline, guild_id, as_of)
    observed = presence(timeline, user_id, scope)
    xp = VoiceXpPolicy().calculate(timeline, user_id, scope)
    progress = LevelPolicy().progress(xp)
    start = history_start(timeline, guild_id)
    return VoiceProfile(
        guild_id=guild_id,
        user_id=user_id,
        level=progress.level,
        total_xp=int(xp),
        level_earned_xp=int(progress.earned),
        level_required_xp=progress.required,
        progress_ratio=float(progress.ratio),
        appearance=LevelAppearancePolicy().for_level(progress.level),
        total_voice_seconds=observed.total_seconds,
        session_count=observed.session_count,
        timezone_label=timezone_label,
        history_since=start.astimezone(ZoneInfo(timezone_label)).date()
        if start is not None and (as_of is None or start < as_of)
        else None,
    )


def companion_colors(
    timeline: VoiceTimeline,
    user_ids: Iterable[int],
    guild_id: int,
    as_of: datetime,
) -> dict[int, int]:
    """Use the same exact lifetime XP and level palette as each companion's card."""
    scope = _lifetime_scope(timeline, guild_id, as_of)
    xp = VoiceXpPolicy()
    levels = LevelPolicy()
    palette = LevelAppearancePolicy()
    return {
        user_id: palette.for_level(
            levels.progress(xp.calculate(timeline, user_id, scope)).level
        ).color
        for user_id in user_ids
    }


def _lifetime_scope(
    timeline: VoiceTimeline, guild_id: int, as_of: datetime | None
) -> VoiceScope:
    if as_of is not None and any(
        room.guild_id == guild_id and room.ended_at > as_of for room in timeline.rooms
    ):
        # A wall-clock rollback can leave retained evidence ahead of this card's cutoff.
        return VoiceScope(
            guild_id=guild_id,
            time_range=TimeRange(datetime.min.replace(tzinfo=UTC), as_of),
        )
    return VoiceScope(guild_id=guild_id)
