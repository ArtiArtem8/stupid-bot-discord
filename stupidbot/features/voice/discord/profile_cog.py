"""Discord orchestration and lifetime owner of voice profile jobs."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, override
from weakref import WeakSet
from zoneinfo import ZoneInfo

import discord
from discord import app_commands

from stupidbot.app.health import ComponentHealth
from stupidbot.common.asyncio import run_in_thread
from stupidbot.discord_ui.base_cog import GenericBaseCog
from stupidbot.discord_ui.feedback import FeedbackType, FeedbackUI
from stupidbot.discord_ui.interaction_flow import defer_command
from stupidbot.features.preferences.reminders import maybe_remind
from stupidbot.features.voice.discord.view import (
    PreparedProfile,
    ProfileDetail,
    ProfileSlice,
    VoiceProfileView,
)
from stupidbot.features.voice.profile.asset_cache import ProfileAssetCache
from stupidbot.features.voice.profile.build import build_profile, companion_colors
from stupidbot.features.voice.profile.details import (
    build_activity_detail,
    build_people_detail,
    build_xp_detail,
)
from stupidbot.features.voice.profile.media import (
    ProfileMedia,
    ProfileMediaRenderer,
    RenderBusyError,
)
from stupidbot.features.voice.profile.presentation import (
    CardIdentity,
    DetailIdentity,
    PeoplePresentation,
)
from stupidbot.features.voice.runtime import AnalyticsUnavailableError
from stupidbot.i18n.catalog import catalog
from stupidbot.i18n.discord import interaction_context, profile_context
from stupidbot.i18n.policy import Language, PresentationContext

if TYPE_CHECKING:
    from stupidbot.app.bot import StupidBot

logger = logging.getLogger(__name__)
_JOB_LIMIT = 4
_DATA_TIMEOUT = 10
_ASSET_TIMEOUT = 5


class VoiceProfileCog(GenericBaseCog["StupidBot"]):
    """Bound profile preparation from snapshot acquisition through native rendering."""

    def __init__(self, bot: StupidBot) -> None:
        super().__init__(bot)
        self._views: WeakSet[VoiceProfileView] = WeakSet()
        self._jobs: set[asyncio.Task[PreparedProfile]] = set()
        self._media_renderer = ProfileMediaRenderer()
        self._asset_cache = ProfileAssetCache()
        self._revision: str | None = None
        self._close_task: asyncio.Task[None] | None = None

    @override
    def command_response_ephemeral(self, _interaction: discord.Interaction) -> bool:
        options: dict[str, object] = dict(iter(_interaction.namespace))
        return options.get("private", True) is not False

    @property
    def runtime_health(self) -> ComponentHealth:
        """Report completed renderer initialization without performing native work."""
        return ComponentHealth(self._revision is not None and self._close_task is None)

    @override
    async def cog_load(self) -> None:
        try:
            self._revision = await self._media_renderer.astart()
        except asyncio.CancelledError:
            try:
                await self.cog_unload()
            except Exception:
                logger.exception("Voice profile cleanup failed during cancelled load")
            raise
        except Exception as error:
            logger.warning(
                "Voice profile unavailable: %s: %.180s",
                type(error).__name__,
                str(error).splitlines()[0] if str(error) else "",
            )
            logger.debug("Voice profile initialization failed", exc_info=True)

    @override
    async def cog_unload(self) -> None:
        self._revision = None
        if self._close_task is None:
            for view in self._views:
                view.stop()
            self._views.clear()
            self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        await asyncio.gather(*self._jobs, return_exceptions=True)
        self._asset_cache.clear()
        await self._media_renderer.aclose()

    @app_commands.command(
        name="voice-profile",
        description=app_commands.locale_str(
            "Your voice profile on this server", domain="voice"
        ),
    )
    @app_commands.describe(
        private=app_commands.locale_str("Show the card only to you", domain="voice")
    )
    @app_commands.guild_only()
    async def voice_profile(
        self,
        interaction: discord.Interaction,
        private: bool = True,
    ) -> None:
        if interaction.guild is None:
            context = await interaction_context(interaction, private=True)
            await FeedbackUI.send(
                interaction,
                feedback_type=FeedbackType.WARNING,
                description=catalog("voice", context.language).pgettext(
                    "guild_only", "This command is only available in a server."
                ),
                ephemeral=True,
            )
            return
        await defer_command(interaction, ephemeral=private)
        if self._revision is None:
            context = await interaction_context(interaction, private=True)
            await FeedbackUI.send(
                interaction,
                feedback_type=FeedbackType.WARNING,
                description=catalog("voice", context.language).pgettext(
                    "unavailable", "Voice profiles are temporarily unavailable."
                ),
                ephemeral=True,
            )
            return
        # Visibility controls delivery; the profile always belongs to its requester.
        context = await profile_context(interaction)
        guild_id, user_id = interaction.guild.id, interaction.user.id

        async def prepare(
            source: ProfileSlice | None, details: tuple[ProfileDetail, ...], full: bool
        ) -> PreparedProfile:
            return await self._prepare(
                guild_id, user_id, context, source, details, full=full
            )

        view = VoiceProfileView(user_id, prepare, private=private)
        self._views.add(view)
        delivered = False
        try:
            delivered = await view.open(interaction)
        except RenderBusyError:
            feedback_context = await interaction_context(interaction, private=True)
            await FeedbackUI.send(
                interaction,
                feedback_type=FeedbackType.INFO,
                description=catalog("voice", feedback_context.language).pgettext(
                    "busy", "Cards are busy right now. Please try again later."
                ),
                ephemeral=True,
            )
        finally:
            if not delivered:
                view.stop()
        if private and delivered:
            await maybe_remind(interaction, context)

    async def _prepare(
        self,
        guild_id: int,
        user_id: int,
        context: PresentationContext,
        source: ProfileSlice | None,
        details: tuple[ProfileDetail, ...],
        *,
        full: bool,
    ) -> PreparedProfile:
        if (
            self._revision is None
            or self._close_task is not None
            or len(self._jobs) >= _JOB_LIMIT
        ):
            raise RenderBusyError("Profile preparation is unavailable")
        task = asyncio.create_task(
            self._render(guild_id, user_id, context, source, details, full=full)
        )
        self._jobs.add(task)
        task.add_done_callback(self._finished)
        # A cancelled interaction cannot release capacity before the worker settles.
        return await asyncio.shield(task)

    def _finished(self, task: asyncio.Task[PreparedProfile]) -> None:
        self._jobs.discard(task)
        if not task.cancelled():
            task.exception()

    async def _render(
        self,
        guild_id: int,
        user_id: int,
        context: PresentationContext,
        source: ProfileSlice | None,
        details: tuple[ProfileDetail, ...],
        *,
        full: bool,
    ) -> PreparedProfile:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            raise RuntimeError("Profile guild is unavailable")
        if source is None:
            source = await self._new_slice(guild, user_id, context)
        main = (
            await self._media_renderer.render(source.profile, source.identity)
            if full
            else None
        )
        identity = DetailIdentity(source.identity, source.profile.appearance)
        images = {
            detail: await self._detail_media(guild, source, identity, detail)
            for detail in details
        }
        return PreparedProfile(source, main, images)

    async def _new_slice(
        self, guild: discord.Guild, user_id: int, context: PresentationContext
    ) -> ProfileSlice:
        user = guild.get_member(user_id) or await guild.fetch_member(user_id)
        try:
            snapshot = await asyncio.wait_for(
                self.bot.voice_analytics.snapshot(guild.id), _DATA_TIMEOUT
            )
        except AnalyticsUnavailableError as error:
            raise RenderBusyError("Voice analytics is recovering") from error
        as_of = datetime.now(UTC)
        profile = await run_in_thread(
            partial(
                build_profile,
                snapshot.timeline,
                user_id,
                guild.id,
                context.timezone.key,
                as_of=as_of,
            )
        )
        return ProfileSlice(
            snapshot.timeline,
            as_of,
            profile,
            await self._identity(guild, user, context),
        )

    async def _identity(
        self, guild: discord.Guild, user: discord.Member, context: PresentationContext
    ) -> CardIdentity:
        avatar_asset = user.display_avatar
        avatar_asset = avatar_asset.with_format(
            "gif" if avatar_asset.is_animated() else "png"
        ).with_size(256)
        icon = guild.icon
        guild_asset = icon.with_format("png").with_size(64) if icon else None
        avatar, guild_icon = await asyncio.gather(
            self._asset_bytes(avatar_asset, "avatar"),
            self._asset_bytes(guild_asset, "guild icon"),
        )
        return CardIdentity(
            user.display_name, guild.name, avatar, guild_icon, language=context.language
        )

    async def _detail_media(
        self,
        guild: discord.Guild,
        source: ProfileSlice,
        identity: DetailIdentity,
        detail: ProfileDetail,
    ) -> ProfileMedia:
        inputs = (
            source.timeline,
            source.profile.user_id,
            source.profile.guild_id,
            source.as_of,
            ZoneInfo(source.profile.timezone_label),
        )
        match detail:
            case ProfileDetail.ACTIVITY:
                activity = await run_in_thread(partial(build_activity_detail, *inputs))
                return await self._media_renderer.render_activity(activity, identity)
            case ProfileDetail.PEOPLE:
                people = await run_in_thread(partial(build_people_detail, *inputs))
                ids = [person.user_id for person in people.companions[:5]]
                colors = await run_in_thread(
                    partial(
                        companion_colors, source.timeline, ids, guild.id, source.as_of
                    )
                )
                names = {
                    person_id: self._display_name(
                        guild, person_id, identity.card.language
                    )
                    for person_id in (
                        *ids,
                        *(bot_id for bot_id, _ in people.bots.by_bot),
                    )
                }
                return await self._media_renderer.render_people(
                    PeoplePresentation(people, names, colors), identity
                )
            case ProfileDetail.XP:
                xp = await run_in_thread(partial(build_xp_detail, *inputs))
                return await self._media_renderer.render_xp(xp, identity)

    def _display_name(
        self, guild: discord.Guild, user_id: int, language: Language
    ) -> str:
        user = guild.get_member(user_id) or self.bot.get_user(user_id)
        return (
            user.display_name
            if user is not None
            else catalog("voice", language).pgettext("unknown_user", "Unknown user")
        )

    async def _asset_bytes(
        self, asset: discord.Asset | None, label: str
    ) -> bytes | None:
        if asset is None:
            return None
        url = str(asset)
        cached = self._asset_cache.get(url)
        if cached is not None:
            return cached
        try:
            data = await asyncio.wait_for(asset.read(), _ASSET_TIMEOUT)
            if len(data) > 2 * 1024 * 1024:
                logger.warning("Voice profile %s exceeds image budget", label)
                return None
            self._asset_cache.put(url, data)
            return data
        except Exception:
            logger.warning("Voice profile %s unavailable", label)
            logger.debug("Asset read traceback", exc_info=True)
            return None


async def setup(bot: StupidBot) -> None:
    """Load the profile command independently of collector load order."""
    await bot.add_cog(VoiceProfileCog(bot))
