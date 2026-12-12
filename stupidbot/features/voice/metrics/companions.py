"""Human co-presence projections; room overlap is counted once per pair."""

from stupidbot.features.voice.read_models import CompanionStat
from stupidbot.features.voice.scope import GLOBAL_SCOPE, VoiceScope, credited_rooms
from stupidbot.features.voice.timeline import VoiceTimeline


def companions(
    timeline: VoiceTimeline, user_id: int, scope: VoiceScope = GLOBAL_SCOPE
) -> tuple[CompanionStat, ...]:
    """Return human shared time; private permits two humans and known bots."""
    shared: dict[int, float] = {}
    private: dict[int, float] = {}
    for room in credited_rooms(timeline, scope):
        humans = room.humans
        if user_id not in humans:
            continue
        seconds = room.seconds
        is_private = len(humans) == 2 and all(
            state.is_bot is not None for state in room.states
        )
        for companion in humans:
            if companion == user_id:
                continue
            shared[companion] = shared.get(companion, 0.0) + seconds
            if is_private:
                private[companion] = private.get(companion, 0.0) + seconds
    return tuple(
        CompanionStat(user, seconds, private.get(user, 0.0))
        for user, seconds in sorted(shared.items())
    )
