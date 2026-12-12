"""Rebuildable human social edges; no graph storage or algorithms."""

from itertools import combinations

from stupidbot.features.voice.scope import GLOBAL_SCOPE, VoiceScope, credited_rooms
from stupidbot.features.voice.timeline import VoiceTimeline


def shared_seconds(
    timeline: VoiceTimeline, scope: VoiceScope = GLOBAL_SCOPE
) -> dict[tuple[int, int], float]:
    """Return canonical (smaller ID, larger ID) edges weighted in seconds."""
    edges: dict[tuple[int, int], float] = {}
    for room in credited_rooms(timeline, scope):
        seconds = room.seconds
        for pair in combinations(room.humans, 2):
            edges[pair] = edges.get(pair, 0.0) + seconds
    return edges
