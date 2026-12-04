"""Profile payload fixtures for view and Discord command tests."""

from dataclasses import replace
from zoneinfo import ZoneInfo

from stupidbot.features.voice.discord.view import (
    PreparedProfile,
    ProfileDetail,
    ProfileSlice,
)
from stupidbot.features.voice.profile.media import ProfileMedia
from stupidbot.features.voice.profile.presentation import CardIdentity
from stupidbot.features.voice.timeline import VoiceTimeline
from stupidbot.i18n.policy import Language, PresentationContext
from tests.features.voice.fixtures import at
from tests.features.voice.profile.test_media import profile_at

CONTEXT = PresentationContext(Language.RU, ZoneInfo("UTC"))


def profile_request(
    guild_id: int = 42,
    user_id: int = 10,
    context: PresentationContext = CONTEXT,
    source: ProfileSlice | None = None,
    details: tuple[ProfileDetail, ...] = (),
    *,
    full: bool = True,
) -> PreparedProfile:
    if source is None:
        source = ProfileSlice(
            VoiceTimeline((), (), ()),
            at(1200),
            replace(
                profile_at(),
                user_id=user_id,
                guild_id=guild_id,
                timezone_label=context.timezone.key,
            ),
            CardIdentity("Listener", "Guild", language=context.language),
        )
    return PreparedProfile(
        source,
        ProfileMedia(b"png", "png") if full else None,
        {detail: ProfileMedia(b"png", "png") for detail in details},
    )
