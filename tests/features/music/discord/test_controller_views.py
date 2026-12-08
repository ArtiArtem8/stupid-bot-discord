"""Tests for track controller lifecycle and component acknowledgement."""

import asyncio
import time
import unittest
from typing import override
from unittest.mock import AsyncMock, MagicMock, call, patch
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import ui

from stupidbot.discord_ui.feedback import FeedbackType, FeedbackUI
from stupidbot.features.music.contracts import ControllerDestroyReason
from stupidbot.features.music.discord.views import (
    TrackControllerManager,
    TrackControllerView,
)
from stupidbot.features.music.discord.views import controller as controller_module
from stupidbot.features.music.playback.models import PlaybackAttempt
from stupidbot.features.preferences.models import PreferenceScope
from stupidbot.features.preferences.repository import PreferencesRepository
from stupidbot.i18n.policy import Language, PresentationContext
from tests.features.music.fixtures import make_entry


def _interaction() -> MagicMock:
    item = MagicMock()
    item.user = MagicMock(spec=discord.Member)
    item.user.voice = MagicMock(channel=MagicMock(spec=discord.VoiceChannel, id=20))
    item.user.guild_permissions = discord.Permissions.none()
    item.client = MagicMock()
    item.client.block_manager = MagicMock()
    item.client.block_manager.is_user_blocked = AsyncMock(return_value=False)
    return item


class TestTrackControllerManager(unittest.IsolatedAsyncioTestCase):
    async def test_preferences_failure_still_delivers_controller(self) -> None:
        bot = MagicMock()
        repository = MagicMock(spec=PreferencesRepository)
        repository.get = AsyncMock(side_effect=OSError("unavailable"))
        bot.preferences_repository = repository
        bot.get_guild.return_value = MagicMock(
            preferred_locale=discord.Locale.american_english
        )
        manager = TrackControllerManager(bot, MagicMock(), MagicMock(), MagicMock())
        attempt = PlaybackAttempt(1, make_entry("playing", length=120_000))
        player = MagicMock(current_attempt=attempt, paused=False, position=0)
        player.guild.get_member.return_value = None
        message = MagicMock(id=12)
        message.channel.id = 10
        channel = MagicMock(send=AsyncMock(return_value=message))

        with patch.object(TrackControllerView, "start_updater"):
            await manager.create_for_user(
                guild_id=1, user_id=2, channel=channel, player=player, attempt=attempt
            )

        view = manager.controllers[1]
        self.addCleanup(view.stop)
        repository.get.assert_awaited_once_with(PreferenceScope.GUILD, 1)
        channel.send.assert_awaited_once()
        self.assertIs(channel.send.call_args.kwargs["view"], view)
        self.assertIs(view.message, message)
        self.assertEqual(view.context.language, Language.EN)
        self.assertEqual(
            channel.send.call_args.kwargs["embed"].footer.text, "Requested by: 2"
        )
        self.assertFalse(view.is_finished())

    async def test_refresh_deleted_message_releases_controller(self) -> None:
        manager = TrackControllerManager(
            MagicMock(), MagicMock(), MagicMock(), MagicMock()
        )
        attempt = PlaybackAttempt(1, make_entry("playing"))
        player = MagicMock(current_attempt=attempt, paused=False, position=0)
        player.guild.id = 1

        async def on_stop(
            view: TrackControllerView, reason: ControllerDestroyReason
        ) -> None:
            await manager.destroy_for_guild(1, reason, requesting_view=view)

        view = TrackControllerView(
            user_id=2,
            player=player,
            guild_id=1,
            attempt=attempt,
            on_stop_callback=on_stop,
            on_player_failure=AsyncMock(),
            on_skip=AsyncMock(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
        )
        message = MagicMock()
        message.edit = AsyncMock(
            side_effect=discord.NotFound(MagicMock(status=404), "deleted")
        )
        view.message = message
        manager.controllers[1] = view
        manager._active_messages[1] = (10, 12)

        with patch.object(manager, "_safe_delete_message", new=AsyncMock()) as delete:
            await asyncio.wait_for(manager.refresh_for_attempt(player, attempt), 1)

        self.assertTrue(view.is_finished())
        self.assertEqual(manager.controllers, {})
        self.assertEqual(manager._active_messages, {})
        delete.assert_awaited_once_with(10, 12)

    async def test_cleanup_stops_and_drains_active_controller(self) -> None:
        entered = asyncio.Event()
        cancelling = asyncio.Event()
        release = asyncio.Event()

        async def update() -> None:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelling.set()
                await release.wait()

        message = MagicMock(delete=AsyncMock())
        bot = MagicMock()
        bot.get_channel.return_value.get_partial_message.return_value = message
        manager = TrackControllerManager(bot, MagicMock(), MagicMock(), MagicMock())
        view = TrackControllerView(
            user_id=2,
            player=MagicMock(),
            guild_id=1,
            attempt=PlaybackAttempt(1, make_entry("playing")),
            on_stop_callback=None,
            on_player_failure=AsyncMock(),
            on_skip=AsyncMock(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
        )
        with patch.object(view, "_loop", side_effect=update):
            view.start_updater()
            await entered.wait()
            manager.controllers[1] = view
            manager._active_messages[1] = (10, 12)
            cleanup = asyncio.create_task(manager.cleanup())
            await cancelling.wait()
            self.assertTrue(view.is_finished())
            self.assertFalse(cleanup.done())
            release.set()
            await cleanup
        self.assertEqual(manager.controllers, {})
        self.assertEqual(manager._active_messages, {})
        message.delete.assert_awaited_once_with()

    async def test_cleanup_during_send_prevents_late_controller_registration(
        self,
    ) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        bot = MagicMock()
        channel = MagicMock(spec=discord.TextChannel, id=10)
        message = MagicMock(id=12, channel=channel, delete=AsyncMock())
        channel.get_partial_message.return_value = message
        bot.get_channel.return_value = channel
        manager = TrackControllerManager(bot, MagicMock(), MagicMock(), MagicMock())
        attempt = PlaybackAttempt(1, make_entry("playing"))
        player = MagicMock(current_attempt=attempt)

        async def send(**_kwargs: object) -> MagicMock:
            entered.set()
            await release.wait()
            return message

        channel.send = AsyncMock(side_effect=send)
        view = MagicMock()
        with patch.object(controller_module, "TrackControllerView", return_value=view):
            creation = asyncio.create_task(
                manager.create_for_user(
                    guild_id=1,
                    user_id=2,
                    channel=channel,
                    player=player,
                    attempt=attempt,
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await manager.cleanup()
                release.set()
                await creation
            finally:
                release.set()
                await asyncio.gather(creation, return_exceptions=True)
            await manager.create_for_user(
                guild_id=1, user_id=2, channel=channel, player=player, attempt=attempt
            )
        self.assertEqual(manager.controllers, {})
        self.assertEqual(manager._active_messages, {})
        self.assertEqual(manager._message_delete_tasks, {})
        view.stop.assert_called_once()
        view.start_updater.assert_not_called()
        channel.send.assert_awaited_once()
        message.delete.assert_awaited_once_with()

    async def test_player_replaced_during_send_does_not_register_controller(
        self,
    ) -> None:
        connection = MagicMock()
        connection.is_current_player.return_value = True
        manager = TrackControllerManager(
            MagicMock(), connection, MagicMock(), MagicMock()
        )
        attempt = PlaybackAttempt(1, make_entry("old"))
        player = MagicMock(current_attempt=attempt)
        message = MagicMock(id=12)
        message.channel.id = 10

        async def send(**_kwargs: object) -> MagicMock:
            connection.is_current_player.return_value = False
            return message

        channel = MagicMock(send=AsyncMock(side_effect=send))
        view = MagicMock()
        with (
            patch.object(controller_module, "TrackControllerView", return_value=view),
            patch.object(
                manager, "_safe_delete_message", new_callable=AsyncMock
            ) as delete,
        ):
            await manager.create_for_user(
                guild_id=1, user_id=2, channel=channel, player=player, attempt=attempt
            )
        delete.assert_awaited_once_with(10, 12)
        self.assertEqual(manager.controllers, {})
        view.start_updater.assert_not_called()

    async def test_stale_view_stop_does_not_remove_new_controller(self) -> None:
        manager = TrackControllerManager(
            MagicMock(), MagicMock(), MagicMock(), MagicMock()
        )
        stale_view = MagicMock()
        current_view = MagicMock()
        manager.controllers[1] = current_view
        cleanup_existing = AsyncMock()

        with patch.object(manager, "_cleanup_existing", cleanup_existing):
            await manager.destroy_for_guild(
                1,
                ControllerDestroyReason.STALE_VIEW,
                requesting_view=stale_view,
            )

        cleanup_existing.assert_not_awaited()
        self.assertIs(manager.controllers[1], current_view)

    async def test_old_track_destroy_does_not_remove_new_controller(self) -> None:
        manager = TrackControllerManager(
            MagicMock(), MagicMock(), MagicMock(), MagicMock()
        )
        current_view = MagicMock(attempt_id=2)
        manager.controllers[1] = current_view
        cleanup_existing = AsyncMock()

        with patch.object(manager, "_cleanup_existing", cleanup_existing):
            await manager.destroy_for_guild(
                1,
                ControllerDestroyReason.TRACK_END,
                expected_attempt_id=1,
            )

        cleanup_existing.assert_not_awaited()
        self.assertIs(manager.controllers[1], current_view)

    async def test_create_for_user_replaces_existing_controller_and_message(
        self,
    ) -> None:
        connection = MagicMock()
        connection.invalidate_player = AsyncMock()
        manager = TrackControllerManager(
            MagicMock(), connection, MagicMock(), MagicMock()
        )
        old_view = MagicMock(spec=TrackControllerView, player=MagicMock())
        manager.controllers[1] = old_view
        manager._active_messages[1] = (10, 20)

        attempt = PlaybackAttempt(2, make_entry("new-track"))
        new_player = MagicMock(current_attempt=attempt)
        message = MagicMock(id=21)
        message.channel.id = 10
        channel = MagicMock()
        channel.send = AsyncMock(return_value=message)
        new_view = MagicMock()
        safe_delete_message = AsyncMock()

        with (
            patch.object(manager, "_safe_delete_message", safe_delete_message),
            patch(
                "stupidbot.features.music.discord.views.controller.TrackControllerView",
                return_value=new_view,
            ) as view_cls,
        ):
            await manager.create_for_user(
                guild_id=1,
                user_id=2,
                channel=channel,
                player=new_player,
                attempt=attempt,
            )

        old_view.close.assert_awaited_once()
        safe_delete_message.assert_awaited_once_with(10, 20)
        self.assertEqual(manager.controllers, {1: new_view})
        self.assertEqual(manager._active_messages, {1: (10, 21)})
        self.assertEqual(
            view_cls.call_args.kwargs["on_player_failure"],
            manager._suspend_player,
        )
        self.assertIs(view_cls.call_args.kwargs["attempt"], attempt)


class TestControllerMessageCleanup(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        self.message = MagicMock(id=20)
        self.message.delete = AsyncMock()
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.get_partial_message.return_value = self.message
        self.bot = MagicMock()
        self.bot.get_channel.return_value = self.channel
        self.bot.fetch_channel = AsyncMock(return_value=self.channel)
        self.manager = TrackControllerManager(
            self.bot, MagicMock(), MagicMock(), MagicMock()
        )
        self.old_view = MagicMock(spec=TrackControllerView, attempt_id=1)
        self.manager.controllers[1] = self.old_view
        self.manager._active_messages[1] = (10, 20)

    @override
    async def asyncTearDown(self) -> None:
        await self.manager.cleanup()

    async def test_cleanup_deletes_active_controller_message(self) -> None:
        await self.manager.cleanup()

        self.old_view.close.assert_awaited_once_with()
        self.message.delete.assert_awaited_once_with()
        self.assertEqual(self.manager.controllers, {})
        self.assertEqual(self.manager._active_messages, {})
        self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_cleanup_delete_failure_does_not_start_retry(self) -> None:
        self.message.delete.side_effect = TimeoutError()

        await self.manager.cleanup()
        await self.manager.cleanup()

        self.message.delete.assert_awaited_once_with()
        self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_successful_delete_does_not_schedule_retry(self) -> None:
        await self.manager.destroy_for_guild(1, ControllerDestroyReason.TRACK_END)

        self.message.delete.assert_awaited_once_with()
        self.assertEqual(self.manager._message_delete_tasks, {})
        self.assertEqual(self.manager._active_messages, {})

    async def test_missing_message_finishes_without_retry(self) -> None:
        self.message.delete.side_effect = discord.NotFound(
            MagicMock(status=404, reason="Not Found"), "missing"
        )

        await self.manager.destroy_for_guild(1, ControllerDestroyReason.TRACK_END)

        self.message.delete.assert_awaited_once_with()
        self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_forbidden_delete_is_logged_without_retry(self) -> None:
        self.message.delete.side_effect = discord.Forbidden(
            MagicMock(status=403, reason="Forbidden"), "denied"
        )

        with self.assertLogs(controller_module.logger, level="WARNING") as captured:
            await self.manager.destroy_for_guild(1, ControllerDestroyReason.TRACK_END)

        self.message.delete.assert_awaited_once_with()
        self.assertEqual(self.manager._message_delete_tasks, {})
        self.assertIn("abandoned", captured.output[0])

    async def test_deterministic_http_errors_do_not_retry(self) -> None:
        for status in (400, 401, 405):
            with self.subTest(status=status):
                self.message.delete.reset_mock()
                self.message.delete.side_effect = discord.HTTPException(
                    MagicMock(status=status, reason="Rejected"), "rejected"
                )

                with self.assertLogs(controller_module.logger, level="WARNING"):
                    await self.manager._safe_delete_message(10, 20)

                self.message.delete.assert_awaited_once_with()
                self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_transient_delete_retries_then_releases_task(self) -> None:
        errors = (
            aiohttp.ClientConnectionError("offline"),
            TimeoutError(),
            discord.HTTPException(MagicMock(status=429, reason="Limited"), "limited"),
            discord.HTTPException(MagicMock(status=500, reason="Failure"), "failure"),
            discord.HTTPException(MagicMock(status=503, reason="Unavailable"), "down"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.message.delete.reset_mock()
                self.message.delete.side_effect = (error, None)
                sleep = AsyncMock()

                with patch.object(asyncio, "sleep", sleep):
                    await self.manager._safe_delete_message(10, 20)
                    task = self.manager._message_delete_tasks[(10, 20)]
                    await task

                self.assertEqual(self.message.delete.await_count, 2)
                sleep.assert_awaited_once_with(2.0)
                self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_transient_channel_fetch_is_retried(self) -> None:
        self.bot.get_channel.return_value = None
        self.bot.fetch_channel.side_effect = (
            aiohttp.ClientConnectionError("offline"),
            self.channel,
        )

        with patch.object(asyncio, "sleep", AsyncMock()):
            await self.manager.destroy_for_guild(1, ControllerDestroyReason.TRACK_END)
            await self.manager._message_delete_tasks[(10, 20)]

        self.assertEqual(self.bot.fetch_channel.await_count, 2)
        self.message.delete.assert_awaited_once_with()
        self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_retry_stops_when_message_is_missing_or_delete_is_terminal(
        self,
    ) -> None:
        errors = (
            discord.NotFound(MagicMock(status=404, reason="Missing"), "missing"),
            discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "denied"),
            discord.HTTPException(MagicMock(status=400, reason="Bad Request"), "bad"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.message.delete.reset_mock()
                self.message.delete.side_effect = (TimeoutError(), error)
                sleep = AsyncMock()

                with patch.object(asyncio, "sleep", sleep):
                    await self.manager._safe_delete_message(10, 20)
                    await self.manager._message_delete_tasks[(10, 20)]

                self.assertEqual(self.message.delete.await_count, 2)
                sleep.assert_awaited_once_with(2.0)
                self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_persistent_transient_failure_exhausts_bounded_attempts(self) -> None:
        self.message.delete.side_effect = TimeoutError()
        sleep = AsyncMock()

        with (
            patch.object(asyncio, "sleep", sleep),
            self.assertLogs(controller_module.logger, level="WARNING") as captured,
        ):
            await self.manager.destroy_for_guild(1, ControllerDestroyReason.TRACK_END)
            await self.manager._message_delete_tasks[(10, 20)]

        self.assertEqual(self.message.delete.await_count, 6)
        self.assertEqual(
            sleep.await_args_list,
            [call(2.0), call(10.0), call(30.0), call(60.0), call(120.0)],
        )
        self.assertEqual(self.manager._message_delete_tasks, {})
        self.assertIn("abandoned after 6 attempts", captured.output[0])

    async def test_retry_sleep_allows_new_controller_and_ignores_stale_destroy(
        self,
    ) -> None:
        self.message.delete.side_effect = (TimeoutError(), None)
        sleeping = asyncio.Event()
        resume = asyncio.Event()

        async def wait_for_retry(_delay: float) -> None:
            sleeping.set()
            await resume.wait()

        attempt = PlaybackAttempt(2, make_entry("new-track"))
        player = MagicMock(current_attempt=attempt)
        new_message = MagicMock(id=21)
        new_message.channel.id = 10
        self.channel.send = AsyncMock(return_value=new_message)
        new_view = MagicMock(spec=TrackControllerView, attempt_id=2)

        with (
            patch.object(asyncio, "sleep", wait_for_retry),
            patch.object(
                controller_module, "TrackControllerView", return_value=new_view
            ),
        ):
            async with asyncio.timeout(5):
                await self.manager.destroy_for_guild(
                    1, ControllerDestroyReason.TRACK_END
                )
                task = self.manager._message_delete_tasks[(10, 20)]
                await sleeping.wait()
                self.assertFalse(self.manager._locks[1].locked())

                await self.manager._safe_delete_message(10, 20)
                self.assertIs(self.manager._message_delete_tasks[(10, 20)], task)
                self.message.delete.assert_awaited_once_with()

                await self.manager.create_for_user(
                    guild_id=1,
                    user_id=2,
                    channel=self.channel,
                    player=player,
                    attempt=attempt,
                )
                await self.manager.destroy_for_guild(
                    1, ControllerDestroyReason.STALE_VIEW, requesting_view=self.old_view
                )
                await self.manager.destroy_for_guild(
                    1, ControllerDestroyReason.TRACK_END, expected_attempt_id=1
                )
                self.assertIs(self.manager.controllers[1], new_view)
                self.assertEqual(self.manager._active_messages[1], (10, 21))
                resume.set()
                await task

        self.assertIs(self.manager.controllers[1], new_view)
        self.assertEqual(self.manager._active_messages[1], (10, 21))
        self.assertEqual(
            self.channel.get_partial_message.call_args_list, [call(20)] * 2
        )
        new_view.stop.assert_not_called()
        self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_cleanup_cancels_sleeping_retry_and_releases_registry(self) -> None:
        self.message.delete.side_effect = TimeoutError()
        sleeping = asyncio.Event()

        async def wait_forever(_delay: float) -> None:
            sleeping.set()
            await asyncio.Event().wait()

        with patch.object(asyncio, "sleep", wait_forever):
            await self.manager.destroy_for_guild(1, ControllerDestroyReason.TRACK_END)
            task = self.manager._message_delete_tasks[(10, 20)]
            await sleeping.wait()
            await self.manager.cleanup()

        self.assertTrue(task.cancelled())
        self.assertEqual(self.manager._message_delete_tasks, {})
        self.message.delete.assert_awaited_once_with()
        await self.manager._safe_delete_message(10, 20)
        self.assertEqual(self.message.delete.await_count, 2)
        self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_cleanup_before_retry_starts_releases_registry(self) -> None:
        self.message.delete.side_effect = TimeoutError()
        await self.manager._safe_delete_message(10, 20)
        task = self.manager._message_delete_tasks[(10, 20)]

        await self.manager.cleanup()

        self.assertTrue(task.cancelled())
        self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_cancelled_immediate_delete_propagates_without_retry(self) -> None:
        self.message.delete.side_effect = asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await self.manager.destroy_for_guild(1, ControllerDestroyReason.TRACK_END)

        self.assertEqual(self.manager._message_delete_tasks, {})

    async def test_inflight_failure_cannot_schedule_retry_after_cleanup(self) -> None:
        deleting = asyncio.Event()
        resume = asyncio.Event()

        async def fail_after_cleanup() -> None:
            deleting.set()
            await resume.wait()
            raise TimeoutError

        self.message.delete.side_effect = fail_after_cleanup
        async with asyncio.TaskGroup() as group:
            group.create_task(
                self.manager.destroy_for_guild(1, ControllerDestroyReason.TRACK_END)
            )
            await deleting.wait()
            await self.manager.cleanup()
            resume.set()

        self.assertEqual(self.manager._message_delete_tasks, {})
        self.message.delete.assert_awaited_once_with()

    async def test_unexpected_retry_error_is_retrieved_logged_and_stopped(self) -> None:
        self.message.delete.side_effect = (TimeoutError(), RuntimeError("bug"))
        finished = asyncio.Event()

        with (
            patch.object(asyncio, "sleep", AsyncMock()),
            self.assertLogs(controller_module.logger, level="ERROR") as captured,
        ):
            await self.manager._safe_delete_message(10, 20)
            task = self.manager._message_delete_tasks[(10, 20)]
            task.add_done_callback(lambda _task: finished.set())
            await finished.wait()

        self.assertEqual(len(captured.records), 1)
        self.assertIsNotNone(captured.records[0].exc_info)
        self.assertEqual(self.message.delete.await_count, 2)
        self.assertEqual(self.manager._message_delete_tasks, {})


class TestTrackControllerView(unittest.IsolatedAsyncioTestCase):
    def test_stuck_footer_retains_requester_and_clears_after_recovery(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        view, player, _ = self._make_view(attempt)
        player.guild.get_member.return_value = None
        player.stuck_attempt = attempt
        self.assertEqual(
            view.make_embed().footer.text,
            "Трек застрял, жду продолжения • Запросил: 10",
        )
        player.stuck_attempt = None
        self.assertEqual(view.make_embed().footer.text, "Запросил: 10")
        self.assertFalse(view.is_finished())
        view.stop()

    def _make_view(
        self,
        attempt: PlaybackAttempt,
        player: MagicMock | None = None,
        *,
        on_stop: AsyncMock | None = None,
    ) -> tuple[TrackControllerView, MagicMock, AsyncMock]:
        if player is None:
            player = MagicMock(current_attempt=attempt, paused=False, position=0)
        player.channel = MagicMock(spec=discord.VoiceChannel, id=20)
        player.seek_attempt = AsyncMock(return_value=True)
        player.toggle_pause_for_attempt = AsyncMock(return_value=True)
        skip = AsyncMock(return_value=True)
        player.skip = skip
        stop_callback = on_stop or AsyncMock()
        view = TrackControllerView(
            user_id=10,
            player=player,
            guild_id=1,
            attempt=attempt,
            on_stop_callback=stop_callback,
            on_player_failure=AsyncMock(),
            on_skip=skip,
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
        )
        return view, player, stop_callback

    def _button(
        self, view: TrackControllerView, custom_id: str
    ) -> ui.Item[TrackControllerView]:
        button = next(
            child
            for child in view.children
            if isinstance(child, ui.Button) and child.custom_id == custom_id
        )
        return button

    def test_embed_bounds_title_and_identifies_requester(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("x" * 500))
        view, player, _ = self._make_view(attempt)
        player.guild.get_member.return_value = MagicMock(display_name="Listener")
        embed = view.make_embed()
        self.assertLessEqual(len(embed.title or ""), 256)
        self.assertEqual(embed.footer.text, "Запросил: Listener")
        player.guild.get_member.return_value = None
        self.assertEqual(view.make_embed().footer.text, "Запросил: 10")
        view.stop()

    def test_view_stores_exact_playback_attempt(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        view, _, _ = self._make_view(attempt)

        self.assertIs(view.attempt, attempt)
        self.assertEqual(view.attempt_id, attempt.attempt_id)

    async def test_skip_calls_player_and_stops_controller_silently(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        on_stop = AsyncMock()
        view, player, _ = self._make_view(
            attempt,
            MagicMock(current_attempt=attempt),
            on_stop=on_stop,
        )
        interaction = _interaction()
        interaction.user.id = 10

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.ack_component",
                new=AsyncMock(),
            ) as acknowledge,
            patch(
                "stupidbot.features.music.discord.views.controller.send_warning",
                new=AsyncMock(),
            ) as send_warning,
        ):
            skip_button = self._button(view, "btn_skip")
            callback = skip_button.callback
            self.assertIsNotNone(callback)
            await callback(interaction)

        acknowledge.assert_awaited_once_with(interaction)
        player.skip.assert_awaited_once_with(player, attempt)
        on_stop.assert_awaited_once_with(view, ControllerDestroyReason.SKIP)
        send_warning.assert_not_awaited()
        self.assertTrue(view.is_finished())

    async def test_remote_listener_is_acknowledged_without_operation(
        self,
    ) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        view, player, _ = self._make_view(attempt)
        interaction = _interaction()
        interaction.user.id = 99
        interaction.user.voice = None

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.ack_component",
                new=AsyncMock(),
            ) as acknowledge,
            patch.object(FeedbackUI, "send", new=AsyncMock()) as send,
        ):
            callback = self._button(view, "btn_restart").callback
            self.assertIsNotNone(callback)
            await callback(interaction)

        send.assert_awaited_once_with(
            interaction,
            feedback_type=FeedbackType.WARNING,
            description="Чтобы управлять музыкой, зайдите в голосовой канал бота.",
            ephemeral=True,
            disable_report_btn=True,
        )
        acknowledge.assert_awaited_once_with(interaction)
        player.seek_attempt.assert_not_awaited()

    async def test_owner_denial_http_error_is_best_effort(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        view, player, _ = self._make_view(attempt)
        interaction = _interaction()
        interaction.user.id = 99
        interaction.user.voice = None
        response = MagicMock(status=500, reason="test")
        error = discord.HTTPException(response, "failed")

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.ack_component",
                new=AsyncMock(),
            ) as acknowledge,
            patch.object(FeedbackUI, "send", new=AsyncMock(side_effect=error)),
            patch(
                "stupidbot.features.music.discord.views.controller.logger.debug"
            ) as debug,
        ):
            callback = self._button(view, "btn_restart").callback
            self.assertIsNotNone(callback)
            await callback(interaction)

        acknowledge.assert_awaited_once_with(interaction)
        player.seek_attempt.assert_not_awaited()
        debug.assert_called_once()

    async def test_restart_acknowledges_before_player_seek(self) -> None:
        calls: list[str] = []
        attempt = PlaybackAttempt(1, make_entry("track"))
        player = MagicMock(current_attempt=attempt, paused=False)

        async def seek(_attempt: PlaybackAttempt, _position: int) -> bool:
            calls.append("seek")
            return True

        view, player, _ = self._make_view(attempt, player)
        player.seek_attempt = AsyncMock(side_effect=seek)
        safe_update = AsyncMock()
        interaction = _interaction()
        interaction.user.id = 10

        async def acknowledge(_interaction: object) -> None:
            calls.append("ack")

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.ack_component",
                new=acknowledge,
            ),
            patch.object(view, "_safe_update", safe_update),
        ):
            restart_button = self._button(view, "btn_restart")
            callback = restart_button.callback
            self.assertIsNotNone(callback)
            await callback(interaction)

        self.assertEqual(calls, ["ack", "seek"])
        player.seek_attempt.assert_awaited_once_with(attempt, 0)

    async def test_seek_buttons_pass_exact_attempt_and_expected_positions(
        self,
    ) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        attempt.entry.track.length = 25_000
        cases = (
            ("btn_restart", False, 0),
            ("btn_back10", False, 5_000),
            ("btn_fwd10", False, 25_000),
            ("btn_restart", True, 0),
            ("btn_back10", True, 2_000),
            ("btn_fwd10", True, 22_000),
        )

        for custom_id, paused, expected_position in cases:
            with self.subTest(custom_id=custom_id, paused=paused):
                player = MagicMock(
                    current_attempt=attempt,
                    current=MagicMock(length=999_000),
                    paused=paused,
                    position=15_000,
                )
                view, player, _ = self._make_view(attempt, player)
                view._is_paused_cache = paused
                view._frozen_position = 12_000
                safe_update = AsyncMock()
                interaction = _interaction()
                interaction.user.id = 10

                with (
                    patch(
                        "stupidbot.features.music.discord.views.controller.ack_component",
                        new=AsyncMock(),
                    ),
                    patch.object(view, "_safe_update", safe_update),
                ):
                    callback = self._button(view, custom_id).callback
                    self.assertIsNotNone(callback)
                    await callback(interaction)

                player.seek_attempt.assert_awaited_once_with(attempt, expected_position)
                safe_update.assert_awaited_once_with(force=True)
                if paused:
                    self.assertEqual(view._frozen_position, expected_position)

    async def test_rejected_seek_preserves_cache_and_does_not_update(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        player = MagicMock(current_attempt=attempt, paused=True, position=15_000)
        view, player, on_stop = self._make_view(attempt, player)
        player.seek_attempt.return_value = False
        view._is_paused_cache = True
        view._frozen_position = 15_000
        view._pause_start_time = 123.0
        safe_update = AsyncMock()
        interaction = _interaction()
        interaction.user.id = 10

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.ack_component",
                new=AsyncMock(),
            ),
            patch.object(view, "_safe_update", safe_update),
        ):
            callback = self._button(view, "btn_back10").callback
            self.assertIsNotNone(callback)
            await callback(interaction)

        self.assertEqual(view._frozen_position, 15_000)
        self.assertTrue(view._is_paused_cache)
        self.assertEqual(view._pause_start_time, 123.0)
        safe_update.assert_not_awaited()
        on_stop.assert_awaited_once_with(view, ControllerDestroyReason.STALE_VIEW)
        player.seek.assert_not_called()

    async def test_pause_resume_handles_lavalink_io_error(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        player = MagicMock(
            current_attempt=attempt,
            paused=False,
            channel=MagicMock(spec=discord.VoiceChannel, id=20),
        )
        player.cleanup = MagicMock()
        on_stop = AsyncMock()
        on_player_failure = AsyncMock()
        view = TrackControllerView(
            user_id=10,
            player=player,
            guild_id=1,
            attempt=attempt,
            on_stop_callback=on_stop,
            on_player_failure=on_player_failure,
            on_skip=AsyncMock(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
        )
        player.toggle_pause_for_attempt = AsyncMock(
            side_effect=aiohttp.ClientConnectionError("down")
        )
        interaction = _interaction()
        interaction.user.id = 10

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.ack_component",
                new=AsyncMock(),
            ),
            patch(
                "stupidbot.features.music.discord.views.controller.send_warning",
                new=AsyncMock(),
            ) as send_warning,
        ):
            pause_button = self._button(view, "btn_pause_resume")
            callback = pause_button.callback
            self.assertIsNotNone(callback)
            await callback(interaction)

        on_player_failure.assert_awaited_once_with(player)
        player.cleanup.assert_not_called()
        on_stop.assert_awaited_once_with(view, ControllerDestroyReason.PLAYER_ERROR)
        send_warning.assert_awaited_once()

    async def test_pause_resume_updates_cache_from_guarded_result(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        player = MagicMock(current_attempt=attempt, paused=False, position=12_000)
        view, player, _ = self._make_view(attempt, player)
        safe_update = AsyncMock()
        interaction = _interaction()
        interaction.user.id = 10

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.ack_component",
                new=AsyncMock(),
            ),
            patch.object(view, "_safe_update", safe_update),
            patch(
                "stupidbot.features.music.discord.views.controller.time.monotonic",
                return_value=50.0,
            ),
        ):
            callback = self._button(view, "btn_pause_resume").callback
            self.assertIsNotNone(callback)
            await callback(interaction)

        player.toggle_pause_for_attempt.assert_awaited_once_with(attempt)
        self.assertTrue(view._is_paused_cache)
        self.assertEqual(view._frozen_position, 12_000)
        self.assertEqual(view._pause_start_time, 50.0)
        safe_update.assert_awaited_once_with(force=True)
        player.pause.assert_not_called()
        player.resume.assert_not_called()

        player.toggle_pause_for_attempt.reset_mock(return_value=True)
        player.toggle_pause_for_attempt.return_value = False
        safe_update.reset_mock()

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.ack_component",
                new=AsyncMock(),
            ),
            patch.object(view, "_safe_update", safe_update),
        ):
            await callback(interaction)

        self.assertFalse(view._is_paused_cache)
        self.assertIsNone(view._pause_start_time)
        safe_update.assert_awaited_once_with(force=True)

    async def test_rejected_pause_preserves_cache_and_does_not_update(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        player = MagicMock(current_attempt=attempt, paused=False, position=20_000)
        view, player, on_stop = self._make_view(attempt, player)
        player.toggle_pause_for_attempt.return_value = None
        view._is_paused_cache = True
        view._frozen_position = 8_000
        view._pause_start_time = 10.0
        safe_update = AsyncMock()
        interaction = _interaction()
        interaction.user.id = 10

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.ack_component",
                new=AsyncMock(),
            ),
            patch.object(view, "_safe_update", safe_update),
        ):
            callback = self._button(view, "btn_pause_resume").callback
            self.assertIsNotNone(callback)
            await callback(interaction)

        self.assertTrue(view._is_paused_cache)
        self.assertEqual(view._frozen_position, 8_000)
        self.assertEqual(view._pause_start_time, 10.0)
        safe_update.assert_not_awaited()
        on_stop.assert_awaited_once_with(view, ControllerDestroyReason.STALE_VIEW)
        player.pause.assert_not_called()
        player.resume.assert_not_called()

    async def test_updater_freezes_pause_position_and_refreshes_on_resume(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track", length=120_000))
        view, player, _ = self._make_view(attempt)
        player.paused = True
        player.position = 12_000
        message = MagicMock(edit=AsyncMock())
        view.message = message

        # Drive individual updater ticks without a timer or background-task race.
        with patch.object(time, "monotonic", return_value=50.0):
            self.assertFalse(await view._handle_pause_state())
            paused_embed = view.make_embed()
            self.assertTrue((paused_embed.description or "").startswith("`0:12`"))
            self.assertEqual(message.edit.await_count, 1)

            player.position = 20_000
            self.assertFalse(await view._handle_pause_state())
            self.assertEqual(view.make_embed().description, paused_embed.description)
            self.assertEqual(message.edit.await_count, 1)

            player.paused = False
            self.assertFalse(await view._handle_pause_state())
            self.assertTrue((view.make_embed().description or "").startswith("`0:20`"))
            self.assertEqual(message.edit.await_count, 2)
            self.assertIsNone(view._pause_start_time)

            self.assertFalse(await view._handle_pause_state())
            self.assertEqual(message.edit.await_count, 2)

        with patch.object(time, "monotonic", return_value=52.0):
            self.assertFalse(await view._handle_pause_state())
        self.assertEqual(message.edit.await_count, 3)
        view.stop()

    async def test_pause_timeout_uses_first_observation_despite_later_ticks(
        self,
    ) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        view, player, on_stop = self._make_view(attempt)
        player.paused = True
        view.message = MagicMock(edit=AsyncMock())

        with patch.object(time, "monotonic", return_value=50.0):
            self.assertFalse(await view._handle_pause_state())
        with patch.object(time, "monotonic", return_value=950.0):
            self.assertFalse(await view._handle_pause_state())
        self.assertFalse(view.is_finished())
        on_stop.assert_not_awaited()

        with patch.object(time, "monotonic", return_value=951.0):
            self.assertTrue(await view._handle_pause_state())
        self.assertTrue(view.is_finished())
        on_stop.assert_awaited_once_with(view, ControllerDestroyReason.TIMEOUT)

    async def test_rejected_skip_stops_controller_as_stale(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        view, player, on_stop = self._make_view(attempt)
        player.skip.return_value = False
        interaction = _interaction()
        interaction.user.id = 10

        with patch(
            "stupidbot.features.music.discord.views.controller.ack_component",
            new=AsyncMock(),
        ):
            callback = self._button(view, "btn_skip").callback
            self.assertIsNotNone(callback)
            await callback(interaction)

        player.skip.assert_awaited_once_with(player, attempt)
        on_stop.assert_awaited_once_with(view, ControllerDestroyReason.STALE_VIEW)

    async def test_invalidation_failure_still_stops_and_warns(self) -> None:
        attempt = PlaybackAttempt(1, make_entry("track"))
        player = MagicMock()
        player.cleanup = MagicMock()
        on_stop = AsyncMock()
        on_player_failure = AsyncMock(side_effect=RuntimeError("unexpected"))
        view = TrackControllerView(
            user_id=10,
            player=player,
            guild_id=1,
            attempt=attempt,
            on_stop_callback=on_stop,
            on_player_failure=on_player_failure,
            on_skip=AsyncMock(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
        )
        interaction = _interaction()

        with (
            patch(
                "stupidbot.features.music.discord.views.controller.logger.exception"
            ) as log_exception,
            patch(
                "stupidbot.features.music.discord.views.controller.send_warning",
                new=AsyncMock(),
            ) as send_warning,
        ):
            await view.handle_player_io_error(interaction)

        on_player_failure.assert_awaited_once_with(player)
        log_exception.assert_called_once()
        on_stop.assert_awaited_once_with(view, ControllerDestroyReason.PLAYER_ERROR)
        send_warning.assert_awaited_once()
        player.cleanup.assert_not_called()
