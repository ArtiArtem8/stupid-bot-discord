"""Conditional voice-hour estimates, separate from exact credited progression."""

from dataclasses import dataclass
from datetime import date, timedelta, tzinfo
from fractions import Fraction

from stupidbot.features.voice.scope import VoiceScope, credited_rooms
from stupidbot.features.voice.timeline import RoomInterval, VoiceTimeline


@dataclass(frozen=True, slots=True)
class VoiceHoursEstimate:
    """A point estimate at the recent pooled pace, without a calibrated interval.

    Evidence includes eligible reconstructed voice. Guild coverage is a separate
    completeness measure; it is neither a probability nor an XP multiplier.
    """

    expected_hours: Fraction
    pace_xp_per_hour: Fraction
    evidence_hours: Fraction
    active_days: int


def estimate_voice_hours(
    timeline: VoiceTimeline,
    user_id: int,
    scope: VoiceScope,
    timezone: tzinfo,
    *,
    remaining_xp: Fraction,
    recent_xp: Fraction,
) -> VoiceHoursEstimate | None:
    """Estimate hours at pooled XP/voice time within the supplied 30-date scope.

    The caller supplies exact remaining and recent XP from canonical policies.
    The scope must contain at least one credited voice hour and positive XP.
    The function performs no I/O and never reweights awards by guild coverage.
    """
    if scope.time_range is None or scope.guild_id is None:
        raise ValueError("Voice-hour estimates require a guild and finite window")
    if recent_xp <= 0:
        return None
    rooms = tuple(
        room for room in credited_rooms(timeline, scope) if user_id in room.humans
    )
    evidence = Fraction(str(sum(room.seconds for room in rooms))) / 3600
    if evidence < 1:
        return None
    pace = recent_xp / evidence
    return VoiceHoursEstimate(
        remaining_xp / pace,
        pace,
        evidence,
        len(_active_dates(rooms, timezone)),
    )


def _active_dates(rooms: tuple[RoomInterval, ...], timezone: tzinfo) -> set[date]:
    days: set[date] = set()
    for room in rooms:
        first = room.started_at.astimezone(timezone).date()
        # Half-open midnight endings do not create an extra active date.
        last = (room.ended_at - timedelta(microseconds=1)).astimezone(timezone).date()
        days.update(
            first + timedelta(days=offset) for offset in range((last - first).days + 1)
        )
    return days
