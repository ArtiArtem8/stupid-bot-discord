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
from stupidbot.features.voice.discord.profile_cog import (
    ProfileSnapshot,
    VoiceProfileCog,
)
from stupidbot.features.voice.discord.view import ProfileAction, VoiceProfileView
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
from stupidbot.features.voice.runtime import VoiceAnalytics
from stupidbot.features.voice.timeline import VoiceReplayState, VoiceTimeline
from stupidbot.i18n.policy import Language, PresentationContext
from tests.features.voice.discord.fixtures import profile_request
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
            self.assertEqual(view.context, expected)
            await repository.save(
                PreferenceScope.USER,
                10,
                Preferences(Language.RU, "UTC", saved.revision),
            )
            await view.perform(ProfileAction.REFRESH, interaction())
            self.assertEqual(prepare.await_count, 2)
            for call in prepare.await_args_list:
                self.assertEqual(call.kwargs["context"], expected)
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
                        fresh_view.context,
                        PresentationContext(Language.RU, ZoneInfo("UTC")),
                    )

    async def test_gif_assets_are_reused_across_new_png_and_webp_cards(self) -> None:
        bot = MagicMock()
        cog = VoiceProfileCog(bot)
        cog._revision = "test"
        item = interaction()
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
                cog,
                "_timeline",
                AsyncMock(
                    side_effect=[
                        ProfileSnapshot(VoiceTimeline((), (), ()), 0, generation)
                        for generation in (0, 0, 1, 2)
                    ]
                ),
            ),
            patch.object(
                cog_module,
                "build_profile",
                side_effect=[
                    profile_at(20),
                    profile_at(5),
                    profile_at(20),
                ],
            ),
            patch.object(
                cog._media_renderer,
                "render",
                AsyncMock(side_effect=[media, ProfileMedia(b"png", "png"), media]),
            ) as render,
        ):
            first = cog._attachment(
                await cog._prepare(
                    item.guild,
                    item.user,
                    context=PresentationContext(Language.RU, ZoneInfo("UTC")),
                ),
                item.filesize_limit,
            )
            second = cog._attachment(
                await cog._prepare(
                    item.guild,
                    item.user,
                    context=PresentationContext(Language.RU, ZoneInfo("UTC")),
                ),
                item.filesize_limit,
            )
            third = cog._attachment(
                await cog._prepare(
                    item.guild,
                    item.user,
                    context=PresentationContext(Language.RU, ZoneInfo("UTC")),
                ),
                item.filesize_limit,
            )
            fourth = cog._attachment(
                await cog._prepare(
                    item.guild,
                    item.user,
                    context=PresentationContext(Language.RU, ZoneInfo("UTC")),
                ),
                item.filesize_limit,
            )
        self.assertEqual(first.filename, "voice-profile.webp")
        self.assertEqual(second.filename, "voice-profile.webp")
        self.assertEqual(third.filename, "voice-profile.png")
        self.assertEqual(fourth.filename, "voice-profile.webp")
        self.assertEqual(render.await_count, 3)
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
        first.close()
        second.close()
        third.close()
        fourth.close()

    async def test_guild_icon_is_shared_between_members_cards(self) -> None:
        cog = VoiceProfileCog(MagicMock())
        cog._revision = "test"
        first, second = interaction(), interaction(user_id=11)
        icon = first.guild.icon.with_format.return_value
        icon.read = AsyncMock(return_value=b"icon")
        for item in (first, second):
            item.user.display_avatar.with_format.return_value.read = AsyncMock(
                return_value=b"avatar"
            )
        with (
            patch.object(
                cog,
                "_timeline",
                AsyncMock(
                    return_value=ProfileSnapshot(VoiceTimeline((), (), ()), 0, 0)
                ),
            ),
            patch.object(cog_module, "build_profile", return_value=profile_at(20)),
            patch.object(
                cog._media_renderer,
                "render",
                AsyncMock(return_value=ProfileMedia(b"webp", "webp")),
            ) as render,
        ):
            for item in (first, second):
                attachment = cog._attachment(
                    await cog._prepare(
                        first.guild,
                        item.user,
                        context=PresentationContext(Language.RU, ZoneInfo("UTC")),
                    ),
                    item.filesize_limit,
                )
                attachment.close()
        self.assertEqual(render.await_count, 2)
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
        bot = MagicMock()
        store = VoiceRepository((await temporary_database(self))[1])
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        bot.voice_analytics = analytics
        cog = VoiceProfileCog(bot)
        await analytics.append("initial", [record(0, VoiceSnapshot((human(),)))])
        await analytics.start()
        await analytics.append("next", [record(3600, VoiceCheckpoint())])
        with patch.object(
            store, "history", side_effect=AssertionError("Unexpected SQL")
        ):
            first = await cog._timeline(1)
            second = await cog._timeline(1)
            self.assertEqual(first, second)
            self.assertEqual(len(first.timeline.rooms), 1)
            self.assertEqual((await cog._timeline(2)).timeline.rooms, ())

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
        bot = MagicMock()
        cog = VoiceProfileCog(bot)
        cog._revision = "test"
        for private, timezone in product((False, True), ("UTC", "Etc/GMT-3")):
            with self.subTest(private=private, timezone=timezone):
                item = interaction()
                bot.get_guild.return_value = item.guild
                item.guild.get_member.return_value = item.user
                attachment = discord.File(BytesIO(b"png"), filename="profile.png")
                with (
                    patch.object(config, "VOICE_PROFILE_TIMEZONE", timezone),
                    patch.object(
                        cog, "_attachment", MagicMock(return_value=attachment)
                    ) as build,
                    patch.object(
                        cog, "_prepare", AsyncMock(side_effect=profile_request)
                    ) as prepare,
                ):
                    await invoke(cog, item, private)
                item.response.defer.assert_awaited_once_with(
                    thinking=True, ephemeral=private
                )
                prepare.assert_awaited_once_with(
                    item.guild,
                    item.user,
                    context=PresentationContext(Language.RU, ZoneInfo(timezone)),
                )
                call = build.call_args
                if call is None:
                    self.fail("The command must build its profile attachment")
                self.assertEqual(call.args[1], item.filesize_limit)
                item.edit_original_response.assert_awaited_once()
                self.assertEqual(
                    item.edit_original_response.call_args.kwargs["attachments"],
                    [attachment],
                )
                self.assertEqual(
                    item.edit_original_response.call_args.kwargs["embeds"], []
                )
                view = item.edit_original_response.call_args.kwargs["view"]
                self.assertIsInstance(view, VoiceProfileView)
                self.assertEqual(len(view.children), 4 if private else 5)
                self.assertIs(view.message, item.edit_original_response.return_value)
                await view.on_timeout()
                view.message.edit.assert_awaited_once_with(view=None)

    async def test_refresh_from_command_replaces_attachment_on_same_message(
        self,
    ) -> None:
        bot = MagicMock()
        cog = VoiceProfileCog(bot)
        cog._revision = "test"
        first = interaction()
        button = interaction()
        bot.get_guild.return_value = first.guild
        first.guild.get_member.side_effect = [first.user, button.user]
        initial = discord.File(BytesIO(b"first"), filename="first.png")
        updated = discord.File(BytesIO(b"second"), filename="second.png")
        with (
            patch.object(cog, "_attachment", MagicMock(side_effect=[initial, updated])),
            patch.object(cog, "_prepare", AsyncMock(side_effect=profile_request)),
        ):
            await invoke(cog, first)
            view = first.edit_original_response.call_args.kwargs["view"]
            await view.buttons[ProfileAction.REFRESH].callback(button)
        button.response.defer.assert_awaited_once()
        button.edit_original_response.assert_awaited_once_with(
            attachments=[updated], embeds=[], view=view
        )
        button.followup.send.assert_not_awaited()
        self.assertIs(view.message, button.edit_original_response.return_value)
        initial.close()
        updated.close()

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
        bot = MagicMock()
        cog = VoiceProfileCog(bot)
        cog._revision = "test"
        first, second = interaction(), interaction()
        second.filesize_limit = 3
        bot.get_guild.return_value = first.guild
        first.guild.get_member.side_effect = [first.user, second.user]
        files = [discord.File(BytesIO(b"png"), filename="card.png") for _ in range(2)]
        with (
            patch.object(cog, "_attachment", MagicMock(side_effect=files)) as build,
            patch.object(
                cog, "_prepare", AsyncMock(side_effect=profile_request)
            ) as prepare,
        ):
            await invoke(cog, first)
            view = first.edit_original_response.call_args.kwargs["view"]
            await view.buttons[ProfileAction.REFRESH].callback(second)
        self.assertIs(prepare.await_args_list[1].args[1], second.user)
        self.assertEqual(build.call_args_list[1].args[1], 3)
        second.edit_original_response.assert_awaited_once()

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

    async def test_real_profile_build_and_upload_fallback(self) -> None:
        cog = VoiceProfileCog(MagicMock())
        cog._revision = "test"
        item = interaction()
        item.guild.icon = None
        avatar = item.user.display_avatar.with_format.return_value
        avatar.read = AsyncMock(return_value=b"avatar")
        snapshot = ProfileSnapshot(VoiceTimeline((), (), ()), 0, 0)
        with (
            patch.object(cog, "_timeline", AsyncMock(return_value=snapshot)),
            patch.object(
                cog._media_renderer,
                "render",
                AsyncMock(return_value=ProfileMedia(b"animated", "webp", b"png")),
            ) as render,
        ):
            first = cog._attachment(
                await cog._prepare(
                    item.guild,
                    item.user,
                    context=PresentationContext(Language.RU, ZoneInfo("UTC")),
                ),
                3,
            )
            second = cog._attachment(
                await cog._prepare(
                    item.guild,
                    item.user,
                    context=PresentationContext(Language.RU, ZoneInfo("UTC")),
                ),
                10,
            )
        self.assertEqual(first.filename, "voice-profile.png")
        self.assertEqual(second.filename, "voice-profile.webp")
        self.assertIsNot(first, second)
        profile = render.call_args.args[0]
        self.assertEqual(
            (profile.guild_id, profile.user_id, profile.level), (42, 10, 1)
        )
        item.user.display_avatar.with_format.assert_called_with("png")
        first.close()
        second.close()
        await cog.cog_unload()

    async def test_analysis_owner_replacement_changes_snapshot_epoch(self) -> None:
        bot = MagicMock()
        cog = VoiceProfileCog(bot)
        snapshots = []
        for _ in range(2):
            analytics = VoiceAnalytics(
                VoiceRepository((await temporary_database(self))[1])
            )
            self.addAsyncCleanup(analytics.close)
            await analytics.start()
            bot.voice_analytics = analytics
            snapshots.append(await cog._timeline(42))
        self.assertNotEqual(snapshots[0].epoch, snapshots[1].epoch)
        self.assertEqual(snapshots[0].generation, snapshots[1].generation)

    async def test_profile_media_uses_the_scoped_replay_version(self) -> None:
        _, database = await temporary_database(self)
        analytics = VoiceAnalytics(VoiceRepository(database))
        self.addAsyncCleanup(analytics.close)
        await analytics.append(
            "initial",
            [
                record(0, VoiceSnapshot((human(10),)), guild=42),
                record(6, VoiceCheckpoint(), guild=42),
            ],
        )
        await analytics.start()
        item = interaction()
        bot = MagicMock(voice_analytics=analytics)
        cog = VoiceProfileCog(bot)
        self.addAsyncCleanup(cog.cog_unload)
        cog._revision = "test"
        context = PresentationContext(Language.EN, ZoneInfo("UTC"))

        async def render(profile: VoiceProfile, _identity: object) -> ProfileMedia:
            return ProfileMedia(str(profile.total_voice_seconds).encode(), "png")

        async def prepare() -> bytes:
            request = await cog._prepare(item.guild, item.user, context=context)
            return request.media.data

        with (
            patch.object(cog, "_asset_bytes", return_value=None),
            patch.object(cog._media_renderer, "render", side_effect=render) as renderer,
        ):
            self.assertEqual(await prepare(), b"6.0")
            await analytics.append(
                "other-guild", [record(7, VoiceSnapshot(()), guild=2)]
            )
            await analytics.start()
            self.assertEqual(await prepare(), b"6.0")
            renderer.assert_awaited_once()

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
            self.assertEqual(await prepare(), b"2.0")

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
                first = await cog._timeline(42)
                await bot.reload_extension(
                    "stupidbot.features.voice.discord.collector_cog"
                )
                second = await cog._timeline(42)
                self.assertEqual(second.epoch, first.epoch)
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
            reveal=AsyncMock(),
            private=False,
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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
            reveal=AsyncMock(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
        )
        public = VoiceProfileView(
            10,
            AsyncMock(),
            reveal=AsyncMock(),
            private=False,
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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
            reveal=AsyncMock(),
            private=False,
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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
            reveal=AsyncMock(),
            private=False,
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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
                    reveal=AsyncMock(),
                    private=private,
                    context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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
            reveal=AsyncMock(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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
            reveal=AsyncMock(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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
            reveal=AsyncMock(),
            private=False,
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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

        async def refresh(_item: discord.Interaction) -> None:
            started.set()
            await release.wait()
            self.assertTrue(message_exists)

        async def delete() -> None:
            nonlocal message_exists
            message_exists = False

        view = VoiceProfileView(
            10,
            refresh,
            reveal=AsyncMock(),
            private=False,
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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

    async def test_timeout_waits_for_refresh_then_removes_controls(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        message = MagicMock(spec=discord.InteractionMessage)
        message.edit = AsyncMock()

        async def refresh(_item: discord.Interaction) -> None:
            started.set()
            await release.wait()
            message.edit.assert_not_awaited()
            view.message = message

        view = VoiceProfileView(
            10,
            refresh,
            reveal=AsyncMock(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
        )
        rendering = asyncio.create_task(
            view.buttons[ProfileAction.REFRESH].callback(interaction())
        )
        await started.wait()
        timing_out = asyncio.create_task(view.on_timeout())
        await view.wait()
        message.edit.assert_not_awaited()
        release.set()
        await asyncio.gather(rendering, timing_out)
        message.edit.assert_awaited_once_with(view=None)
        self.assertTrue(view.is_finished())

    async def test_queued_clicks_cannot_refresh_after_delete(self) -> None:
        refresh = AsyncMock()
        view = VoiceProfileView(
            10,
            refresh,
            reveal=AsyncMock(),
            private=False,
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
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

        async def refresh(item: discord.Interaction) -> None:
            started.set()
            await release.wait()
            await item.edit_original_response(attachments=[updated])

        view = VoiceProfileView(
            10,
            refresh,
            reveal=AsyncMock(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
        )
        updated = discord.File(BytesIO(b"image"), filename="updated.png")
        first = interaction()
        second = interaction()
        running = asyncio.create_task(
            view.buttons[ProfileAction.REFRESH].callback(first)
        )
        await started.wait()
        await view.buttons[ProfileAction.REFRESH].callback(second)
        second.response.send_message.assert_awaited_once()
        self.assertIn("уже обновляется", second.response.send_message.call_args.args[0])
        release.set()
        await running
        first.response.defer.assert_awaited_once()
        first.edit_original_response.assert_awaited_once_with(attachments=[updated])
        updated.close()


class TestColdReadBudget(unittest.IsolatedAsyncioTestCase):
    async def test_default_budget_rejects_fifth_request_and_recovers_capacity(
        self,
    ) -> None:
        bot = MagicMock()
        bot.voice_analytics = MagicMock(spec=VoiceAnalytics)
        cog = VoiceProfileCog(bot)
        self.addAsyncCleanup(cog.cog_unload)
        release = asyncio.Event()
        started = [asyncio.Event() for _ in range(4)]
        snapshot = ProfileSnapshot(VoiceTimeline((), (), ()), 1, 1)

        async def read(_analytics: VoiceAnalytics, _guild_id: int) -> ProfileSnapshot:
            await release.wait()
            return snapshot

        async def request(index: int) -> ProfileSnapshot:
            started[index].set()
            return await cog._timeline(index + 1)

        with patch.object(cog, "_read_snapshot", side_effect=read):
            readers = [asyncio.create_task(request(index)) for index in range(4)]
            try:
                await asyncio.gather(*(event.wait() for event in started))
                with self.assertRaises(RenderBusyError):
                    await asyncio.wait_for(cog._timeline(5), timeout=1)
            finally:
                release.set()
                await asyncio.gather(*readers)
            self.assertIs(await cog._timeline(5), snapshot)

    async def test_cancelled_replay_retains_admission_until_worker_finishes(
        self,
    ) -> None:
        _, database = await temporary_database(self)
        bot = MagicMock()
        bot.voice_analytics = VoiceAnalytics(VoiceRepository(database))
        self.addAsyncCleanup(bot.voice_analytics.close)
        await bot.voice_analytics.start()
        cog = VoiceProfileCog(bot)
        entered, release = threading.Event(), threading.Event()

        def replay(_records: object) -> VoiceTimeline:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("Test did not release replay")
            return VoiceTimeline((), (), ())

        with (
            patch.object(VoiceReplayState, "snapshot", side_effect=replay),
            patch.object(cog_module, "_TIMELINE_REQUEST_LIMIT", 1),
        ):
            reader = asyncio.create_task(cog._timeline(1))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                reader.cancel()
                with self.assertRaises(RenderBusyError):
                    await cog._timeline(2)
                self.assertFalse(reader.done())
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await reader
        await cog._timeline(2)
        await cog.cog_unload()
