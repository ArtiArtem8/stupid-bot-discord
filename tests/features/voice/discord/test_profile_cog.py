"""Voice profile command privacy, owner control and attachment behavior."""

import asyncio
import os
import sys
import threading
import unittest
from io import BytesIO
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord
from PIL import Image

import stupidbot.features.voice.discord.collector_cog
from stupidbot import settings as config
from stupidbot.app.bot import StupidBot
from stupidbot.discord_ui.feedback import FeedbackUI
from stupidbot.features.preferences.models import Preferences, PreferenceScope
from stupidbot.features.preferences.repository import PreferencesRepository
from stupidbot.features.voice.discord import profile_cog as cog_module
from stupidbot.features.voice.discord import view as view_module
from stupidbot.features.voice.discord.profile_cog import VoiceProfileCog
from stupidbot.features.voice.discord.view import (
    PreparedProfile,
    ProfileAction,
    ProfileDetail,
    ProfileSlice,
    VoiceProfileView,
)
from stupidbot.features.voice.facts import (
    GapReason,
    ObservationGap,
    VoiceCheckpoint,
    VoiceSnapshot,
)
from stupidbot.features.voice.profile.media import ProfileMedia, RenderBusyError
from stupidbot.features.voice.profile.model import VoiceProfile
from stupidbot.features.voice.profile.rendering.avatar import load_avatar
from stupidbot.features.voice.profile.rendering.raster import Box
from stupidbot.features.voice.repository import VoiceRepository
from stupidbot.features.voice.runtime import AnalysisSnapshot, VoiceAnalytics
from stupidbot.features.voice.timeline import VoiceReplayState, VoiceTimeline
from stupidbot.i18n.policy import Language, PresentationContext
from tests.features.voice.discord.fixtures import CONTEXT, profile_request
from tests.features.voice.fixtures import at, human, record
from tests.features.voice.profile.test_media import profile_at
from tests.storage.fixtures import temporary_database


def interaction(user_id: int = 10, *, guild: bool = True) -> MagicMock:
    item = MagicMock(spec=discord.Interaction)
    item.client = MagicMock()
    item.client.block_manager = MagicMock()
    item.client.block_manager.is_user_blocked = AsyncMock(return_value=False)
    item.user = MagicMock(spec=discord.Member)
    item.user.id = user_id
    item.user.name = "listener"
    item.user.display_name = "Listener"
    item.filesize_limit = 5 * 1024 * 1024
    item.user.display_avatar.is_animated.return_value = False
    item.user.display_avatar.with_format.return_value.read = AsyncMock(
        side_effect=OSError("CDN unavailable")
    )
    avatar = item.user.display_avatar.with_format.return_value
    avatar.with_size.return_value = avatar
    item.guild = MagicMock(spec=discord.Guild) if guild else None
    if item.guild is not None:
        item.guild.id = 42
        item.guild.name = "Guild"
        item.guild.get_member.return_value = None
        icon = item.guild.icon.with_format.return_value
        icon.with_size.return_value = icon
    item.response.defer = AsyncMock()
    item.response.is_done.return_value = False
    item.response.send_message = AsyncMock()
    item.edit_original_response = AsyncMock()
    message = MagicMock(spec=discord.InteractionMessage)
    message.edit = AsyncMock()
    item.edit_original_response.return_value = message
    item.delete_original_response = AsyncMock()
    item.followup.send = AsyncMock()
    return item


def profile_cog(item: MagicMock) -> VoiceProfileCog:
    analytics = MagicMock(spec=VoiceAnalytics)
    analytics.snapshot.return_value = AnalysisSnapshot(VoiceTimeline((), (), ()), 1)
    bot = MagicMock(voice_analytics=analytics)
    bot.get_guild.return_value = item.guild
    item.guild.get_member.return_value = item.user
    cog = VoiceProfileCog(bot)
    cog._revision = "test"
    return cog


async def invoke(cog: VoiceProfileCog, item: MagicMock, private: bool = True) -> None:
    await cog.voice_profile._do_call(item, {"private": private})


class TestVoiceProfileCog(unittest.IsolatedAsyncioTestCase):
    async def test_public_profile_freezes_personal_language_and_calendar_for_refresh(
        self,
    ) -> None:
        _, database = await temporary_database(self)
        repository = PreferencesRepository(database)
        await repository.save(
            PreferenceScope.GUILD, 42, Preferences(Language.EN, "Europe/London")
        )
        saved = await repository.save(
            PreferenceScope.USER, 10, Preferences(Language.RU, "Europe/Moscow")
        )
        item = interaction()
        item.guild_id = 42
        item.extras = {}
        item.client.preferences_repository = repository
        bot = MagicMock()
        bot.get_guild.return_value = item.guild
        item.guild.get_member.return_value = item.user
        cog = VoiceProfileCog(bot)
        cog._revision = "test"
        expected = PresentationContext(Language.RU, ZoneInfo("Europe/Moscow"))
        with patch.object(
            cog, "_prepare", AsyncMock(side_effect=profile_request)
        ) as prepare:
            await invoke(cog, item, private=False)
            item.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
            delivered = item.edit_original_response.await_args
            if delivered is None:
                self.fail("Expected a delivered profile")
            view = delivered.kwargs["view"]
            self.assertIsInstance(view, VoiceProfileView)
            if not isinstance(view, VoiceProfileView):
                self.fail("Expected profile controls")
            self.addCleanup(view.stop)
            await repository.save(
                PreferenceScope.USER,
                10,
                Preferences(Language.RU, "UTC", saved.revision),
            )
            await view.perform(ProfileAction.REFRESH, interaction())
            self.assertEqual(prepare.await_count, 2)
            for call in prepare.await_args_list:
                self.assertEqual(call.args[2], expected)
            for private in (True, False):
                with self.subTest(private=private):
                    fresh = interaction()
                    fresh.guild_id = 42
                    fresh.extras = {}
                    fresh.client.preferences_repository = repository
                    await invoke(cog, fresh, private=private)
                    fresh.response.defer.assert_awaited_once_with(
                        thinking=True, ephemeral=private
                    )
                    fresh_view = fresh.edit_original_response.call_args.kwargs["view"]
                    self.addCleanup(fresh_view.stop)
                    self.assertEqual(
                        fresh_view.slice.profile.timezone_label,
                        "UTC",
                    )

    async def test_gif_assets_are_reused_across_new_png_and_webp_cards(self) -> None:
        item = interaction()
        cog = profile_cog(item)
        self.addAsyncCleanup(cog.cog_unload)
        item.user.display_avatar.is_animated.return_value = True
        avatar = item.user.display_avatar.with_format.return_value
        output = BytesIO()
        with Image.new("RGB", (16, 16), "red") as first_frame:
            with Image.new("RGB", (16, 16), "blue") as second_frame:
                first_frame.save(
                    output,
                    "GIF",
                    save_all=True,
                    append_images=[second_frame],
                    duration=[80, 120],
                    loop=0,
                )
        gif = output.getvalue()
        avatar.read = AsyncMock(return_value=gif)
        icon = item.guild.icon.with_format.return_value
        icon.read = AsyncMock(return_value=b"guild-icon-bytes")
        media = ProfileMedia(b"webp", "webp")
        with (
            patch.object(
                cog_module, "build_profile", side_effect=[profile_at(20), profile_at(5)]
            ),
            patch.object(
                cog._media_renderer,
                "render",
                side_effect=[media, ProfileMedia(b"png", "png")],
            ) as render,
        ):
            await invoke(cog, item, private=False)
            first = item.edit_original_response.call_args.kwargs
            button = interaction()
            await first["view"].perform(ProfileAction.REFRESH, button)
        self.assertEqual(first["attachments"][0].filename, "voice-profile.webp")
        updated = button.edit_original_response.call_args.kwargs
        self.assertEqual(updated["attachments"][0].filename, "voice-profile.png")
        for call in render.call_args_list:
            identity = call.args[1]
            self.assertEqual(identity.avatar_bytes, gif)
            self.assertEqual(identity.guild_icon_png, b"guild-icon-bytes")
            decoded = load_avatar(identity.avatar_bytes, Box(0, 0, 92, 92))
            if decoded is None:
                self.fail("Cached GIF lost its animation")
            self.assertEqual(len(decoded.frames), 2)
            self.assertEqual(decoded.ends_ms, (80, 200))
            self.assertNotEqual(
                decoded.frames[0].tobytes(), decoded.frames[1].tobytes()
            )
        item.user.display_avatar.with_format.assert_called_with("gif")
        avatar.with_size.assert_called_with(256)
        icon.with_size.assert_called_with(64)
        avatar.read.assert_awaited_once()
        icon.read.assert_awaited_once()

    async def test_guild_icon_is_shared_between_members_cards(self) -> None:
        first, second = interaction(), interaction(user_id=11)
        cog = profile_cog(first)
        self.addAsyncCleanup(cog.cog_unload)
        first.guild.get_member.side_effect = [first.user, second.user]
        icon = first.guild.icon.with_format.return_value
        icon.read = AsyncMock(return_value=b"icon")
        identities = [
            (await cog._new_slice(first.guild, item.user.id, CONTEXT)).identity
            for item in (first, second)
        ]
        self.assertEqual(
            [identity.guild_icon_png for identity in identities], [b"icon", b"icon"]
        )
        icon.read.assert_awaited_once()

    async def test_changed_asset_url_downloads_new_bytes(self) -> None:
        cog = VoiceProfileCog(MagicMock())
        asset = MagicMock(spec=discord.Asset)
        asset.configure_mock(
            **{
                "__str__.return_value": "https://cdn.discordapp.com/icons/42/old.png?size=64"
            }
        )
        asset.read = AsyncMock(side_effect=[b"old", b"new"])
        self.assertEqual(await cog._asset_bytes(asset, "guild icon"), b"old")
        self.assertEqual(await cog._asset_bytes(asset, "guild icon"), b"old")
        asset.configure_mock(
            **{
                "__str__.return_value": "https://cdn.discordapp.com/icons/42/new.png?size=64"
            }
        )
        self.assertEqual(await cog._asset_bytes(asset, "guild icon"), b"new")
        self.assertEqual(asset.read.await_count, 2)

    async def test_failed_and_oversized_downloads_are_retried(self) -> None:
        cog = VoiceProfileCog(MagicMock())
        for failed in (TimeoutError(), b"x" * (2 * 1024 * 1024 + 1)):
            with self.subTest(failed=type(failed).__name__):
                asset = MagicMock(spec=discord.Asset)
                asset.read = AsyncMock(side_effect=[failed, b"valid"])
                with self.assertLogs(cog_module.logger, level="WARNING"):
                    self.assertIsNone(await cog._asset_bytes(asset, "guild icon"))
                self.assertEqual(await cog._asset_bytes(asset, "guild icon"), b"valid")
                self.assertEqual(asset.read.await_count, 2)

    async def test_format_and_size_are_part_of_the_asset_cache_key(self) -> None:
        cog = VoiceProfileCog(MagicMock())
        original = discord.Asset(
            state=MagicMock(),
            url="https://cdn.discordapp.com/avatars/10/a_hash.gif?size=1024",
            key="a_hash",
            animated=True,
        )
        gif = original.with_format("gif").with_size(256)
        png = original.with_format("png").with_size(256)
        small_png = original.with_format("png").with_size(64)
        self.assertTrue(str(gif).endswith("a_hash.gif?size=256"))
        with patch.object(
            discord.Asset, "read", AsyncMock(side_effect=[b"gif", b"png", b"small"])
        ) as read:
            for asset, expected in (
                (gif, b"gif"),
                (png, b"png"),
                (small_png, b"small"),
            ):
                self.assertEqual(await cog._asset_bytes(asset, "avatar"), expected)
                self.assertEqual(await cog._asset_bytes(asset, "avatar"), expected)
        self.assertEqual(read.await_count, 3)

    async def test_unload_releases_image_cache(self) -> None:
        cog = VoiceProfileCog(MagicMock())
        asset = MagicMock(spec=discord.Asset)
        asset.read = AsyncMock(return_value=b"icon")
        await cog._asset_bytes(asset, "guild icon")
        await cog.cog_unload()
        self.assertIsNone(cog._asset_cache.get(str(asset)))

    async def test_ram_snapshot_updates_without_querying_sql_on_ready_reads(
        self,
    ) -> None:
        item = interaction()
        cog = profile_cog(item)
        store = VoiceRepository((await temporary_database(self))[1])
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await store.append(
            "initial", [record(0, VoiceSnapshot((human(10),)), guild=42)]
        )
        await analytics.start()
        cog.bot.voice_analytics = analytics
        with patch.object(
            store, "history", side_effect=AssertionError("Unexpected SQL")
        ):
            first = await cog._new_slice(item.guild, 10, CONTEXT)
            await analytics.append("next", [record(3600, VoiceCheckpoint(), guild=42)])
            second = await cog._new_slice(item.guild, 10, CONTEXT)
        self.assertEqual(first.profile.total_voice_seconds, 0)
        self.assertEqual(second.profile.total_voice_seconds, 3600)

    async def test_guild_only_failure_is_ephemeral_without_defer(self) -> None:
        bot = MagicMock()
        cog = VoiceProfileCog(bot)
        cog._revision = "test"
        item = interaction(guild=False)
        await invoke(cog, item)
        item.response.send_message.assert_awaited_once()
        self.assertTrue(item.response.send_message.call_args.kwargs["ephemeral"])
        item.response.defer.assert_not_awaited()

    async def test_public_and_private_defer_before_same_message_attachment(
        self,
    ) -> None:
        for private, timezone in product((False, True), ("UTC", "Etc/GMT-3")):
            with self.subTest(private=private, timezone=timezone):
                item = interaction()
                cog = profile_cog(item)
                self.addAsyncCleanup(cog.cog_unload)
                with (
                    patch.object(config, "VOICE_PROFILE_TIMEZONE", timezone),
                    patch.object(
                        cog, "_prepare", AsyncMock(side_effect=profile_request)
                    ) as prepare,
                ):
                    await invoke(cog, item, private)
                item.response.defer.assert_awaited_once_with(
                    thinking=True, ephemeral=private
                )
                prepare.assert_awaited_once_with(
                    42,
                    10,
                    PresentationContext(Language.RU, ZoneInfo(timezone)),
                    None,
                    (),
                    full=True,
                )
                item.edit_original_response.assert_awaited_once()
                edit = item.edit_original_response.call_args.kwargs
                self.assertEqual(
                    [file.filename for file in edit["attachments"]],
                    ["voice-profile.png"],
                )
                self.assertEqual(edit["embeds"], [])
                view = edit["view"]
                self.assertIsInstance(view, VoiceProfileView)
                self.assertEqual(len(view.children), 4 if private else 5)
                message = item.edit_original_response.return_value
                self.assertIs(view.message, message)
                await view.on_timeout()
                message.edit.assert_awaited_once_with(view=None)
                self.assertIsNone(view.slice)

    async def test_refresh_from_command_replaces_attachment_on_same_message(
        self,
    ) -> None:
        first, button = interaction(), interaction()
        cog = profile_cog(first)
        self.addAsyncCleanup(cog.cog_unload)
        with patch.object(
            cog._media_renderer,
            "render",
            side_effect=[ProfileMedia(b"png", "png"), ProfileMedia(b"webp", "webp")],
        ):
            await invoke(cog, first)
            view = first.edit_original_response.call_args.kwargs["view"]
            await view.buttons[ProfileAction.REFRESH].callback(button)
        button.response.defer.assert_awaited_once()
        button.edit_original_response.assert_awaited_once()
        edit = button.edit_original_response.call_args.kwargs
        self.assertEqual(
            [file.filename for file in edit["attachments"]], ["voice-profile.webp"]
        )
        self.assertEqual(edit["embeds"], [])
        self.assertIs(edit["view"], view)
        button.followup.send.assert_not_awaited()
        self.assertIs(view.message, button.edit_original_response.return_value)

    async def test_native_start_failure_leaves_cog_loaded_with_safe_feedback(
        self,
    ) -> None:
        bot = MagicMock()
        cog = VoiceProfileCog(bot)
        with patch.object(
            cog._media_renderer, "start", side_effect=RuntimeError("private host path")
        ):
            with self.assertLogs(cog_module.logger, level="WARNING"):
                await cog.cog_load()
        self.assertIsNone(cog._revision)
        item = interaction()
        with patch.object(FeedbackUI, "send", AsyncMock()) as send:
            await invoke(cog, item)
        self.assertEqual(
            send.call_args.kwargs["description"],
            "Голосовые профили временно недоступны.",
        )
        self.assertNotIn("private host", send.call_args.kwargs["description"])
        await cog.cog_unload()
        await cog.cog_unload()

    async def test_missing_inkscape_does_not_prevent_bot_from_loading_cog(self) -> None:
        database_path, _ = await temporary_database(self)
        with TemporaryDirectory() as directory:
            with patch.dict(
                os.environ,
                {"INKSCAPE_BIN": str(Path(directory) / "missing-inkscape.exe")},
            ):
                async with StupidBot(database_path=database_path) as bot:
                    await bot.restore_state()
                    cog = VoiceProfileCog(bot)
                    with self.assertLogs(cog_module.logger, level="WARNING"):
                        await bot.add_cog(cog)
                    self.assertIs(bot.get_cog("VoiceProfileCog"), cog)
                    self.assertIsNotNone(bot.tree.get_command("voice-profile"))
                    self.assertIsNone(cog._revision)
                    with patch.object(FeedbackUI, "send", AsyncMock()) as send:
                        await invoke(cog, interaction())
                    self.assertEqual(
                        send.call_args.kwargs["description"],
                        "Голосовые профили временно недоступны.",
                    )
                    self.assertTrue(send.call_args.kwargs["ephemeral"])
                    await bot.remove_cog("VoiceProfileCog")
                    self.assertTrue(cog._media_renderer._closed)

    async def test_cancelled_load_preserves_cancellation_after_cleanup_failure(
        self,
    ) -> None:
        database_path, _ = await temporary_database(self)
        bot = StupidBot(database_path=database_path)
        self.addAsyncCleanup(bot.close)
        cog = VoiceProfileCog(bot)
        started = asyncio.Event()
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        failure = BrokenPipeError("renderer close failed")
        close_renderer = cog._media_renderer.aclose

        async def start_renderer() -> str:
            started.set()
            await asyncio.Event().wait()
            return "unused"

        async def fail_cleanup() -> None:
            cleanup_started.set()
            await release_cleanup.wait()
            await close_renderer()
            raise failure

        with (
            patch.object(cog._media_renderer, "astart", side_effect=start_renderer),
            patch.object(cog._media_renderer, "aclose", side_effect=fail_cleanup),
        ):
            loading = asyncio.create_task(bot.add_cog(cog))
            try:
                async with asyncio.timeout(2):
                    await started.wait()
                    loading.cancel("shutdown")
                    with self.assertLogs(cog_module.logger, level="ERROR") as logs:
                        await cleanup_started.wait()
                        self.assertFalse(loading.done())
                        release_cleanup.set()
                        with self.assertRaises(asyncio.CancelledError) as raised:
                            await loading
                    self.assertEqual(raised.exception.args, ("shutdown",))
                    self.assertEqual(len(logs.records), 1)
                    info = logs.records[0].exc_info
                    if not info:
                        self.fail("Expected the cleanup failure traceback")
                    self.assertIs(info[1], failure)
            finally:
                release_cleanup.set()
                if not loading.done():
                    loading.cancel()
                await asyncio.gather(loading, return_exceptions=True)
        self.assertTrue(loading.cancelled())
        self.assertTrue(cog._media_renderer._closed)
        self.assertIsNone(bot.get_cog("VoiceProfileCog"))
        self.assertIsNone(bot.tree.get_command("voice-profile"))

    async def test_refresh_resolves_member_again_and_honors_new_upload_limit(
        self,
    ) -> None:
        first, second = interaction(), interaction()
        cog = profile_cog(first)
        self.addAsyncCleanup(cog.cog_unload)
        second.filesize_limit = 3
        second.user.display_name = "Renamed"
        first.guild.get_member.side_effect = [first.user, second.user]
        with patch.object(
            cog._media_renderer,
            "render",
            return_value=ProfileMedia(b"webp", "webp", b"png"),
        ):
            await invoke(cog, first)
            view = first.edit_original_response.call_args.kwargs["view"]
            await view.buttons[ProfileAction.REFRESH].callback(second)
        first_file = first.edit_original_response.call_args.kwargs["attachments"][0]
        updated = second.edit_original_response.call_args.kwargs["attachments"][0]
        self.assertEqual(first_file.filename, "voice-profile.webp")
        self.assertEqual(updated.filename, "voice-profile.png")
        self.assertIn("Renamed", updated.description)
        self.assertEqual(first.guild.get_member.call_count, 2)

    async def test_full_queue_uses_safe_busy_feedback(self) -> None:
        bot = MagicMock()
        cog = VoiceProfileCog(bot)
        cog._revision = "test"
        item = interaction()
        bot.get_guild.return_value = item.guild
        item.guild.get_member.return_value = item.user
        with (
            patch.object(cog, "_prepare", AsyncMock(side_effect=RenderBusyError())),
            patch.object(FeedbackUI, "send", AsyncMock()) as send,
        ):
            await invoke(cog, item)
        self.assertEqual(
            send.call_args.kwargs["description"],
            "Не удаётся создать карточку прямо сейчас. Попробуйте чуть позже.",
        )

    async def test_unavailable_analytics_owner_uses_safe_busy_feedback(self) -> None:
        database_path, _ = await temporary_database(self)
        async with StupidBot(database_path=database_path) as bot:
            await bot.restore_state()
            await bot.voice_analytics.close()
            cog = VoiceProfileCog(bot)
            self.addAsyncCleanup(cog.cog_unload)
            cog._revision = "test"
            item = interaction()
            item.guild.get_member.return_value = item.user
            with (
                patch.object(bot, "get_guild", return_value=item.guild),
                patch.object(FeedbackUI, "send", AsyncMock()) as send,
            ):
                await invoke(cog, item)
            send.assert_awaited_once()
            self.assertEqual(
                send.call_args.kwargs["description"],
                "Не удаётся создать карточку прямо сейчас. Попробуйте чуть позже.",
            )
            self.assertTrue(send.call_args.kwargs["ephemeral"])
            item.edit_original_response.assert_not_awaited()

    async def test_profile_media_tracks_scoped_visible_input_across_analytics_changes(
        self,
    ) -> None:
        _, database = await temporary_database(self)
        analytics = VoiceAnalytics(VoiceRepository(database))
        self.addAsyncCleanup(analytics.close)
        await analytics.append(
            "initial",
            [
                record(0, VoiceSnapshot((human(10),)), guild=42),
                record(1, VoiceSnapshot(()), guild=2),
                record(6, VoiceCheckpoint(), guild=42),
            ],
        )
        await analytics.start()
        item = interaction()
        cog = profile_cog(item)
        cog.bot.voice_analytics = analytics
        self.addAsyncCleanup(cog.cog_unload)

        def render(profile: VoiceProfile, _identity: object) -> ProfileMedia:
            return ProfileMedia(str(profile.total_voice_seconds).encode(), "png")

        async def prepare() -> PreparedProfile:
            return await cog._prepare(42, 10, CONTEXT, None, (), full=True)

        with patch.object(
            cog._media_renderer, "_render_sync", side_effect=render
        ) as renderer:
            first = await prepare()
            self.assertEqual(first.main, ProfileMedia(b"6.0", "png"))
            await analytics.append(
                "other-guild", [record(7, VoiceCheckpoint(), guild=2)]
            )
            self.assertIs((await prepare()).main, first.main)
            renderer.assert_called_once()
            await analytics.append(
                "late-loss",
                [
                    record(
                        8,
                        ObservationGap(at(2), None, GapReason.WRITE_FAILURE),
                        guild=None,
                    )
                ],
            )
            after = await prepare()
            self.assertEqual(after.main, ProfileMedia(b"2.0", "png"))
            replacement = MagicMock(spec=VoiceAnalytics)
            replacement.snapshot.return_value = AnalysisSnapshot(
                VoiceTimeline((), (), ()), 1
            )
            with patch.object(cog.bot, "voice_analytics", replacement):
                self.assertEqual((await prepare()).main, ProfileMedia(b"0", "png"))

    def test_companion_names_resolve_from_discord_caches(self) -> None:
        item = interaction()
        cog = profile_cog(item)
        member = MagicMock(spec=discord.Member, display_name="Member name")
        user = MagicMock(spec=discord.User, display_name="User name")
        item.guild.get_member.side_effect = [member, None, None]
        with patch.object(cog.bot, "get_user", side_effect=[user, None]):
            self.assertEqual(
                [cog._display_name(item.guild, i, Language.EN) for i in range(3)],
                ["Member name", "User name", "Unknown user"],
            )
        item.guild.fetch_member.assert_not_called()

    async def test_real_collector_reload_preserves_profile_access(self) -> None:
        # Extension loading replaces sys.modules entries and the package's
        # module attribute; restore both so other tests keep their class refs.
        with (
            patch.dict(sys.modules),
            patch.object(
                stupidbot.features.voice.discord,
                "collector_cog",
                stupidbot.features.voice.discord.collector_cog,
            ),
            patch.object(config, "VOICE_PROBE_ENABLED", False),
        ):
            database_path, _ = await temporary_database(self)
            async with StupidBot(database_path=database_path) as bot:
                await bot.restore_state()
                cog = VoiceProfileCog(bot)
                await bot.load_extension(
                    "stupidbot.features.voice.discord.collector_cog"
                )
                item = interaction()
                item.guild.get_member.return_value = item.user
                first = await cog._new_slice(item.guild, item.user.id, CONTEXT)
                await bot.reload_extension(
                    "stupidbot.features.voice.discord.collector_cog"
                )
                second = await cog._new_slice(item.guild, item.user.id, CONTEXT)
                self.assertEqual(second.profile, first.profile)
                self.assertEqual(second.timeline, first.timeline)

    def test_command_exposes_only_private(self) -> None:
        self.assertEqual(
            [p.name for p in VoiceProfileCog.voice_profile.parameters], ["private"]
        )
        self.assertIs(VoiceProfileCog.voice_profile.parameters[0].default, True)


class TestVoiceProfileView(unittest.IsolatedAsyncioTestCase):
    async def test_other_user_cannot_use_public_controls(self) -> None:
        refresh = AsyncMock()
        view = VoiceProfileView(
            10,
            refresh,
            private=False,
        )
        item = interaction(user_id=11)
        self.assertFalse(await view.interaction_check(item))
        refresh.assert_not_awaited()
        item.delete_original_response.assert_not_awaited()
        item.response.send_message.assert_awaited_once_with(
            "Это не ваша карточка.", ephemeral=True
        )

    async def test_private_view_hides_delete_and_public_view_has_trash(
        self,
    ) -> None:
        private = VoiceProfileView(
            10,
            AsyncMock(),
        )
        public = VoiceProfileView(
            10,
            AsyncMock(),
            private=False,
        )
        self.assertEqual(len(private.children), 4)
        self.assertNotIn(ProfileAction.DELETE, private.buttons)
        self.assertEqual(len(public.children), 5)
        self.assertEqual(
            str(public.buttons[ProfileAction.DELETE].emoji),
            "<:trash:1554958233444032653>",
        )
        self.assertIsNone(public.buttons[ProfileAction.DELETE].label)
        self.assertEqual(
            public.buttons[ProfileAction.DELETE].style, discord.ButtonStyle.danger
        )

    async def test_owner_can_delete_public_card_and_stop_controls(self) -> None:
        refresh = AsyncMock()
        view = VoiceProfileView(
            10,
            refresh,
            private=False,
        )
        item = interaction()
        self.assertTrue(await view.interaction_check(item))
        await view.buttons[ProfileAction.DELETE].callback(item)
        item.response.defer.assert_awaited_once_with()
        item.delete_original_response.assert_awaited_once_with()
        self.assertTrue(view.is_finished())
        refresh.assert_not_awaited()

    async def test_delete_already_missing_card_stops_controls(self) -> None:
        view = VoiceProfileView(
            10,
            AsyncMock(),
            private=False,
        )
        item = interaction()
        item.delete_original_response.side_effect = discord.NotFound(
            MagicMock(status=404), "Unknown message"
        )
        await view.buttons[ProfileAction.DELETE].callback(item)
        self.assertTrue(view.is_finished())

    async def test_timeout_removes_controls_without_deleting_card(self) -> None:
        for private in (False, True):
            with self.subTest(private=private):
                view = VoiceProfileView(
                    10,
                    AsyncMock(),
                    private=private,
                )
                message = MagicMock(spec=discord.InteractionMessage)
                message.edit = AsyncMock()
                message.delete = AsyncMock()
                view.message = message
                await view.on_timeout()
                message.edit.assert_awaited_once_with(view=None)
                message.delete.assert_not_awaited()
                self.assertTrue(view.is_finished())

    async def test_timeout_before_delivery_and_after_external_delete_is_safe(
        self,
    ) -> None:
        view = VoiceProfileView(
            10,
            AsyncMock(),
        )
        await view.on_timeout()
        self.assertTrue(view.is_finished())
        message = MagicMock(spec=discord.InteractionMessage)
        message.edit = AsyncMock(
            side_effect=discord.NotFound(MagicMock(status=404), "Unknown message")
        )
        view.message = message
        await view.on_timeout()
        self.assertTrue(view.is_finished())

    async def test_timeout_logs_http_failure_and_keeps_controls_stopped(self) -> None:
        view = VoiceProfileView(
            10,
            AsyncMock(),
        )
        message = MagicMock(spec=discord.InteractionMessage)
        message.edit = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=503), "Unavailable")
        )
        view.message = message
        with self.assertLogs(view_module.logger, level="WARNING") as logs:
            await view.on_timeout()
        self.assertIn("HTTP 503", logs.output[0])
        self.assertTrue(view.is_finished())

    async def test_control_errors_preserve_type_for_global_feedback(self) -> None:
        view = VoiceProfileView(
            10,
            AsyncMock(),
            private=False,
        )
        item = interaction()
        error = discord.HTTPException(MagicMock(status=503), "Unavailable")
        with patch.object(
            view_module, "handle_app_command_error", AsyncMock()
        ) as handle:
            await view.on_error(item, error, view.buttons[ProfileAction.DELETE])
        handle.assert_awaited_once_with(item, error)

    async def test_delete_waits_for_refresh_before_removing_card(self) -> None:
        started, release, deletion_deferred = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        message_exists = True

        async def refresh(
            _source: ProfileSlice | None, details: tuple[ProfileDetail, ...], full: bool
        ) -> PreparedProfile:
            started.set()
            await release.wait()
            self.assertTrue(message_exists)
            return profile_request(details=details, full=full)

        async def delete() -> None:
            nonlocal message_exists
            message_exists = False

        view = VoiceProfileView(
            10,
            refresh,
            private=False,
        )
        first, second = interaction(), interaction()
        second.response.defer.side_effect = deletion_deferred.set
        second.delete_original_response.side_effect = delete
        rendering = asyncio.create_task(
            view.buttons[ProfileAction.REFRESH].callback(first)
        )
        await started.wait()
        deleting = asyncio.create_task(
            view.buttons[ProfileAction.DELETE].callback(second)
        )
        await deletion_deferred.wait()
        second.delete_original_response.assert_not_awaited()
        release.set()
        await asyncio.gather(rendering, deleting)
        self.assertFalse(message_exists)
        self.assertTrue(view.is_finished())

    async def test_timeout_during_preparation_prevents_edit_and_releases_slice(
        self,
    ) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        item = interaction()
        message = item.edit_original_response.return_value

        async def refresh(
            _source: ProfileSlice | None, details: tuple[ProfileDetail, ...], full: bool
        ) -> PreparedProfile:
            started.set()
            await release.wait()
            return profile_request(details=details, full=full)

        view = VoiceProfileView(10, refresh)
        view.message = message
        view.slice = profile_request().source
        rendering = asyncio.create_task(view.perform(ProfileAction.REFRESH, item))
        await started.wait()
        timing_out = asyncio.create_task(view.on_timeout())
        await view.wait()
        self.assertIsNone(view.slice)
        release.set()
        await asyncio.gather(rendering, timing_out)
        item.edit_original_response.assert_not_awaited()
        message.edit.assert_awaited_once_with(view=None)
        self.assertIsNone(view.message)

    async def test_queued_clicks_cannot_refresh_after_delete(self) -> None:
        refresh = AsyncMock()
        view = VoiceProfileView(
            10,
            refresh,
            private=False,
        )
        item = interaction()
        await view.buttons[ProfileAction.DELETE].callback(item)
        await view.buttons[ProfileAction.REFRESH].callback(interaction())
        await view.buttons[ProfileAction.DELETE].callback(interaction())
        refresh.assert_not_awaited()
        item.delete_original_response.assert_awaited_once()

    async def test_refresh_edits_same_message_and_concurrent_click_is_ignored(
        self,
    ) -> None:
        started, release = asyncio.Event(), asyncio.Event()

        async def refresh(
            _source: ProfileSlice | None, details: tuple[ProfileDetail, ...], full: bool
        ) -> PreparedProfile:
            started.set()
            await release.wait()
            return profile_request(details=details, full=full)

        view = VoiceProfileView(10, refresh)
        first, second = interaction(), interaction()
        running = asyncio.create_task(view.perform(ProfileAction.REFRESH, first))
        await started.wait()
        await view.perform(ProfileAction.REFRESH, second)
        second.response.send_message.assert_awaited_once()
        self.assertIn("уже обновляется", second.response.send_message.call_args.args[0])
        release.set()
        await running
        first.response.defer.assert_awaited_once()
        first.edit_original_response.assert_awaited_once()
        self.assertEqual(
            first.edit_original_response.call_args.kwargs["attachments"][0].filename,
            "voice-profile.png",
        )


class TestPreparationBudget(unittest.IsolatedAsyncioTestCase):
    async def test_fifth_request_is_rejected_before_snapshot(self) -> None:
        item = interaction()
        cog = profile_cog(item)
        self.addAsyncCleanup(cog.cog_unload)
        entered, release = asyncio.Event(), asyncio.Event()
        snapshot = AnalysisSnapshot(VoiceTimeline((), (), ()), 1)
        active = 0

        async def read(_guild_id: int) -> AnalysisSnapshot:
            nonlocal active
            active += 1
            if active == 4:
                entered.set()
            await release.wait()
            return snapshot

        with (
            patch.object(
                cog.bot.voice_analytics, "snapshot", side_effect=read
            ) as read_snapshot,
            patch.object(
                cog._media_renderer, "render", return_value=ProfileMedia(b"png", "png")
            ),
        ):
            readers = [
                asyncio.create_task(cog._prepare(42, 10, CONTEXT, None, (), full=True))
                for _ in range(4)
            ]
            try:
                await asyncio.wait_for(entered.wait(), 5)
                with self.assertRaises(RenderBusyError):
                    await cog._prepare(42, 10, CONTEXT, None, (), full=True)
                self.assertEqual(read_snapshot.await_count, 4)
            finally:
                release.set()
                await asyncio.gather(*readers)
            self.assertIsNotNone(
                await cog._prepare(42, 10, CONTEXT, None, (), full=True)
            )

    async def test_cancelled_replay_retains_admission_until_worker_finishes(
        self,
    ) -> None:
        _, database = await temporary_database(self)
        item = interaction()
        cog = profile_cog(item)
        analytics = VoiceAnalytics(VoiceRepository(database))
        cog.bot.voice_analytics = analytics
        self.addAsyncCleanup(analytics.close)
        self.addAsyncCleanup(cog.cog_unload)
        await analytics.start()
        entered, release = threading.Event(), threading.Event()

        def replay(_guild: object) -> VoiceTimeline:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("Test did not release replay")
            return VoiceTimeline((), (), ())

        with (
            patch.object(VoiceReplayState, "snapshot", side_effect=replay),
            patch.object(cog_module, "_JOB_LIMIT", 1),
            patch.object(
                cog._media_renderer, "render", return_value=ProfileMedia(b"png", "png")
            ),
        ):
            reader = asyncio.create_task(
                cog._prepare(42, 10, CONTEXT, None, (), full=True)
            )
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                reader.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await reader
                with self.assertRaises(RenderBusyError):
                    await cog._prepare(42, 10, CONTEXT, None, (), full=True)
                closing = asyncio.Event()

                async def unload() -> None:
                    closing.set()
                    await cog.cog_unload()

                close = asyncio.create_task(unload())
                await closing.wait()
                self.assertFalse(close.done())
            finally:
                release.set()
                await cog.cog_unload()
            await close
