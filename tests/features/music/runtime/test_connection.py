"""Tests for music connection manager behavior."""

import asyncio
import contextlib
import gc
import ssl
import time
import unittest
import weakref
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from functools import partial
from typing import Any, cast, override
from unittest.mock import AsyncMock, MagicMock, PropertyMock, call, patch

import aiohttp
import discord
import mafic
from aiohttp import web
from aiohttp.test_utils import TestServer
from mafic.utils.tasks import await_owned

from stupidbot import settings as config
from stupidbot.features.music.errors import NodeNotConnectedError
from stupidbot.features.music.playback.player import MusicPlayer, music_player_factory
from stupidbot.features.music.results import (
    MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
    VoiceCheckResult,
)
from stupidbot.features.music.runtime import connection as connection_module
from stupidbot.features.music.runtime.connection import (
    ConnectionManager,
    _AvailabilityResult,
)
from stupidbot.features.music.runtime.state import StateManager
from stupidbot.features.music.runtime.voice_lifecycle import VoiceLifecycleHandlers

_CreateSession = Callable[
    [mafic.Node[discord.Client]], Coroutine[Any, Any, aiohttp.ClientSession]
]


class _FakeMusicPlayer:
    def __init__(
        self,
        guild: MagicMock,
        node: object | None = None,
        *,
        connected: bool = True,
    ) -> None:
        self.guild = guild
        self.assigned_node = node
        if isinstance(node, MagicMock):
            node.get_player.return_value = self
            node.session_id = "test"
        self._is_stale = False
        self.connected = connected
        self.channel = MagicMock()
        self._disconnect_task: asyncio.Task[None] | None = None

    @property
    def is_stale(self) -> bool:
        return self._is_stale

    def mark_stale(self) -> None:
        self._is_stale = True

    async def transfer_to(self, node: object) -> None:
        self.assigned_node = node

    async def disconnect(self, *, force: bool = False) -> None:
        _ = force
        return None

    @property
    def disconnect_started(self) -> bool:
        return self._disconnect_task is not None

    async def wait_for_disconnect(self) -> None:
        task = self._disconnect_task
        if task is not None:
            # Same helper Mafic uses: a caller cancellation surfaces only
            # after the owned teardown settles.
            await await_owned(task)


def _as_music_player(player: _FakeMusicPlayer) -> MusicPlayer:
    return cast(MusicPlayer, cast(object, player))


class _DispatchBot:
    """Minimal commands.Bot surface used by Discord/Mafic event dispatch."""

    def __init__(self) -> None:
        self.user = MagicMock(id=123456789)
        self._connection = MagicMock()
        self._connection._remove_voice_client = MagicMock()
        self.listeners: dict[str, list[Callable[..., Coroutine[Any, Any, None]]]] = {}
        self.tasks: set[asyncio.Task[None]] = set()

    async def wait_until_ready(self) -> None:
        return None

    def is_closed(self) -> bool:
        return False

    def add_listener(
        self, func: Callable[..., Coroutine[Any, Any, None]], name: str
    ) -> None:
        self.listeners.setdefault(name, []).append(func)

    def remove_listener(
        self, func: Callable[..., Coroutine[Any, Any, None]], name: str
    ) -> None:
        with contextlib.suppress(ValueError):
            self.listeners.get(name, []).remove(func)

    def dispatch(self, event: str, *args: object) -> None:
        for func in tuple(self.listeners.get(f"on_{event}", ())):
            task = asyncio.create_task(func(*args))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)


class _ZeroBackoff:
    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def delay(self) -> float:
        return 0.0


class TestConnectionManager(unittest.IsolatedAsyncioTestCase):
    async def test_competing_channel_join_cannot_move_first_session(self) -> None:
        guild = MagicMock(id=123, voice_client=None)
        first_channel = MagicMock(spec=discord.VoiceChannel, id=10)
        second_channel = MagicMock(spec=discord.VoiceChannel, id=20)
        entered, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
        player = _FakeMusicPlayer(guild)
        player.channel = first_channel

        async def connect(**_kwargs: object) -> _FakeMusicPlayer:
            entered.set()
            await release.wait()
            guild.voice_client = player
            return player

        async def competing_join() -> object:
            queued.set()
            return await self.manager.join(guild, second_channel)

        first_channel.connect = AsyncMock(side_effect=connect)
        second_channel.connect = AsyncMock()
        with (
            patch.object(self.manager, "ensure_available", return_value=True),
            patch.object(self.manager, "is_player_usable", return_value=True),
            patch.object(self.manager, "_move_player", new=AsyncMock()) as move,
        ):
            first = asyncio.create_task(self.manager.join(guild, first_channel))
            await entered.wait()
            second = asyncio.create_task(competing_join())
            await queued.wait()
            release.set()
            self.assertEqual(await first, (VoiceCheckResult.SUCCESS, None))
            self.assertEqual(await second, (VoiceCheckResult.OTHER_CHANNEL, None))
        self.assertIs(guild.voice_client, player)
        self.assertIs(player.channel, first_channel)
        second_channel.connect.assert_not_awaited()
        move.assert_not_awaited()

    async def test_shutdown_drains_accepted_join_and_rejects_queued_and_late_joins(
        self,
    ) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        queued_entered, closing_entered = asyncio.Event(), asyncio.Event()
        guild = MagicMock(id=123, voice_client=None)
        channel = MagicMock()
        pool = MagicMock(close=AsyncMock())
        self.manager.pool = pool

        async def connect(**_kwargs: object) -> _FakeMusicPlayer:
            entered.set()
            await release.wait()
            player = _FakeMusicPlayer(guild)
            guild.voice_client = player
            return player

        async def queued_join() -> object:
            queued_entered.set()
            return await self.manager.join(guild, channel)

        async def close() -> None:
            closing_entered.set()
            await self.manager.cleanup()

        channel.connect = AsyncMock(side_effect=connect)
        with (
            patch.object(self.manager, "ensure_available", return_value=True),
            patch.object(self.manager, "is_player_usable", return_value=True),
        ):
            joining = asyncio.create_task(self.manager.join(guild, channel))
            await entered.wait()
            queued = asyncio.create_task(queued_join())
            await queued_entered.wait()
            closing = asyncio.create_task(close())
            await closing_entered.wait()
            self.assertFalse(closing.done())
            pool.close.assert_not_awaited()
            unavailable = (VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None)
            self.assertEqual(await self.manager.join(guild, channel), unavailable)
            release.set()
            self.assertEqual(await joining, unavailable)
            self.assertEqual(await queued, unavailable)
            await closing
        channel.connect.assert_awaited_once()
        pool.close.assert_awaited_once()
        self.manager.start_lazy_connect()
        self.assertIsNone(self.manager._lazy_connect_task)
        self.assertFalse(await self.manager.ensure_available())
        with self.assertRaises(NodeNotConnectedError):
            await self.manager.initialize()

    async def test_cancelled_shutdown_waiter_does_not_interrupt_connection_drain(
        self,
    ) -> None:
        closing_entered = asyncio.Event()
        lock = asyncio.Lock()
        self.manager._join_locks[123] = lock
        self.manager.pool = MagicMock(close=AsyncMock())

        async def close() -> None:
            closing_entered.set()
            await self.manager.cleanup()

        async with lock:
            closing = asyncio.create_task(close())
            await closing_entered.wait()
            closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)
            self.manager.pool.close.assert_not_awaited()
            self.assertIsNotNone(self.manager._connection_drain_task)
            drain = self.manager._connection_drain_task
            if drain is not None:
                self.assertFalse(drain.done())
        await self.manager.cleanup()
        self.manager.pool.close.assert_awaited_once()

    async def test_readiness_can_recover_after_transient_false(self) -> None:
        player = MagicMock()
        with (
            patch.object(self.manager, "is_current_player", return_value=True),
            patch.object(self.manager, "is_player_usable", side_effect=[False, True]),
            patch.object(asyncio, "sleep", new_callable=AsyncMock) as wait,
        ):
            self.assertTrue(await self.manager.wait_voice_ready(player))
        wait.assert_awaited_once()

    @override
    def setUp(self) -> None:
        self.bot = MagicMock()
        self.bot.get_guild = MagicMock()
        self.manager = ConnectionManager(self.bot)
        player_patch = patch(
            "stupidbot.features.music.runtime.connection.MusicPlayer", _FakeMusicPlayer
        )
        player_patch.start()
        self.addCleanup(player_patch.stop)

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_initialize_connects_node(self, mock_pool_class: Any) -> None:
        mock_pool_instance = MagicMock(label_to_node={})
        mock_pool_instance.nodes = []
        mock_pool_instance.create_node = AsyncMock()
        mock_pool_class.return_value = mock_pool_instance
        manager = ConnectionManager(self.bot)

        await manager.initialize()
        if manager._http is not None:
            self.addAsyncCleanup(manager._http.close)

        mock_pool_instance.create_node.assert_awaited_once_with(
            host=config.LAVALINK_HOST,
            port=config.LAVALINK_PORT,
            password=config.LAVALINK_PASSWORD,
            label=config.LAVALINK_NODE_LABEL,
            secure=config.LAVALINK_SECURE,
            session=manager._http,
            player_cls=_FakeMusicPlayer,
        )

    async def test_get_player_returns_player(self) -> None:
        guild_mock = MagicMock()
        player_instance = _FakeMusicPlayer(guild_mock)
        guild_mock.voice_client = player_instance
        self.bot.get_guild.return_value = guild_mock
        is_player_usable = MagicMock(return_value=True)

        with patch.object(self.manager, "is_player_usable", is_player_usable):
            player = self.manager.get_player(123)

        self.assertIs(player, player_instance)

    async def test_get_player_hides_stale_player_when_node_unavailable(self) -> None:
        guild_mock = MagicMock()
        guild_mock.voice_client = _FakeMusicPlayer(guild_mock)
        self.bot.get_guild.return_value = guild_mock
        is_player_usable = MagicMock(return_value=False)

        with patch.object(self.manager, "is_player_usable", is_player_usable):
            player = self.manager.get_player(123)

        self.assertIsNone(player)

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_get_player_hides_player_with_node_not_in_pool(
        self, mock_pool_class: Any
    ) -> None:
        guild_mock = MagicMock()

        mock_pool = MagicMock(label_to_node={})
        mock_pool.nodes = []
        mock_pool_class.return_value = mock_pool
        manager = ConnectionManager(self.bot)
        player = _FakeMusicPlayer(
            guild_mock,
            MagicMock(label="orphaned", available=True),
        )
        guild_mock.voice_client = player
        self.bot.get_guild.return_value = guild_mock

        with self.assertLogs(
            "stupidbot.features.music.runtime.connection",
            level="WARNING",
        ) as captured:
            result = manager.get_player(
                123,
                failure_context="successful_join_missing_player",
            )

        self.assertIsNone(result)
        warning = captured.records[0].getMessage()
        self.assertIn("Player unusable guild=123", warning)
        self.assertIn("player_connected=True", warning)
        self.assertIn("node_label=orphaned", warning)
        self.assertIn("node_in_pool=False", warning)
        self.assertIn("node_available=True", warning)

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_get_player_hides_player_with_unavailable_node(
        self, mock_pool_class: Any
    ) -> None:
        guild_mock = MagicMock()

        node = MagicMock(label="down", available=False)
        mock_pool = MagicMock(label_to_node={})
        mock_pool.nodes = [node]
        mock_pool.label_to_node = {"down": node}
        mock_pool_class.return_value = mock_pool
        manager = ConnectionManager(self.bot)
        player = _FakeMusicPlayer(guild_mock, node)
        guild_mock.voice_client = player
        self.bot.get_guild.return_value = guild_mock

        with self.assertLogs(
            "stupidbot.features.music.runtime.connection",
            level="WARNING",
        ) as captured:
            result = manager.get_player(
                123,
                failure_context="successful_join_missing_player",
            )

        self.assertIsNone(result)
        warning = captured.records[0].getMessage()
        self.assertIn("node_label=down", warning)
        self.assertIn("node_in_pool=True", warning)
        self.assertIn("node_available=False", warning)

    def test_registered_non_stale_player_is_current(self) -> None:
        guild = MagicMock(id=123)
        player = _FakeMusicPlayer(guild)
        guild.voice_client = player
        self.bot.get_guild.return_value = guild

        result = self.manager.is_current_player(player)

        self.assertTrue(result)
        self.bot.get_guild.assert_called_once_with(123)

    def test_registered_stale_player_is_not_current(self) -> None:
        guild = MagicMock(id=123)
        player = _FakeMusicPlayer(guild)
        player.mark_stale()
        guild.voice_client = player
        self.bot.get_guild.return_value = guild

        result = self.manager.is_current_player(player)

        self.assertFalse(result)

    def test_other_player_for_same_guild_is_not_current(self) -> None:
        guild = MagicMock(id=123)
        current_player = _FakeMusicPlayer(guild)
        other_player = _FakeMusicPlayer(guild)
        guild.voice_client = current_player
        self.bot.get_guild.return_value = guild

        result = self.manager.is_current_player(other_player)

        self.assertFalse(result)

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    def test_non_current_player_is_not_usable_with_available_node(
        self, mock_pool_class: Any
    ) -> None:
        guild = MagicMock(id=123)
        node = MagicMock(label="MAIN", available=True)
        current_player = _FakeMusicPlayer(guild, node)
        other_player = _FakeMusicPlayer(guild, node)
        guild.voice_client = current_player
        self.bot.get_guild.return_value = guild
        mock_pool_class.return_value.nodes = [node]
        manager = ConnectionManager(self.bot)

        result = manager.is_player_usable(other_player)

        self.assertFalse(result)

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    def test_current_player_with_available_node_is_usable(
        self, mock_pool_class: Any
    ) -> None:
        guild = MagicMock(id=123)
        node = MagicMock(available=True)
        player = _FakeMusicPlayer(guild, node)
        guild.voice_client = player
        self.bot.get_guild.return_value = guild
        mock_pool_class.return_value.nodes = [node]
        manager = ConnectionManager(self.bot)

        result = manager.is_player_usable(player)

        self.assertTrue(result)

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    def test_disconnected_current_player_is_not_usable(
        self, mock_pool_class: Any
    ) -> None:
        guild = MagicMock(id=123)
        node = MagicMock(available=True)
        player = _FakeMusicPlayer(guild, node, connected=False)
        guild.voice_client = player
        self.bot.get_guild.return_value = guild
        mock_pool_class.return_value.nodes = [node]
        manager = ConnectionManager(self.bot)

        result = manager.is_player_usable(player)

        self.assertFalse(result)

    async def test_join_already_connected(self) -> None:
        guild = MagicMock()

        vc = MagicMock(spec=discord.VoiceClient)
        channel_mock = MagicMock(spec=discord.VoiceChannel)
        channel_mock.id = 100

        type(vc).channel = PropertyMock(return_value=channel_mock)
        guild.voice_client = vc

        channel_to_join = MagicMock(spec=discord.VoiceChannel)
        channel_to_join.id = 100

        res, old = await self.manager.join(guild, channel_to_join)
        self.assertEqual(res, VoiceCheckResult.ALREADY_CONNECTED)
        self.assertIsNone(old)

    async def test_join_returns_unavailable_without_connecting_voice(self) -> None:
        guild = MagicMock()
        guild.voice_client = None
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.connect = AsyncMock()
        ensure_available = AsyncMock(return_value=False)

        with patch.object(self.manager, "ensure_available", ensure_available):
            res, old = await self.manager.join(guild, channel)

        self.assertEqual(res, VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE)
        self.assertIsNone(old)
        channel.connect.assert_not_called()

    async def test_join_connects_new_player_when_service_is_available(self) -> None:
        guild = MagicMock()
        guild.id = 123
        guild.voice_client = None
        player = _FakeMusicPlayer(guild)
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.connect = AsyncMock(return_value=player)
        ensure_available = AsyncMock(return_value=True)

        with (
            patch.object(self.manager, "ensure_available", ensure_available),
            patch.object(self.manager, "is_player_usable", return_value=True),
        ):
            result = await self.manager.join(guild, channel)

        self.assertEqual(result, (VoiceCheckResult.SUCCESS, None))
        channel.connect.assert_awaited_once_with(
            cls=music_player_factory,
            timeout=8.0,
        )

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_join_rejects_disconnected_player_returned_by_connect(
        self, mock_pool_class: Any
    ) -> None:
        guild = MagicMock(id=123, voice_client=None)
        node = MagicMock(label="MAIN", available=True)
        player = _FakeMusicPlayer(guild, node, connected=False)
        self.bot.get_guild.return_value = guild
        mock_pool_class.return_value.nodes = [node]
        manager = ConnectionManager(self.bot)
        channel = MagicMock(spec=discord.VoiceChannel)

        async def connect(**_kwargs: object) -> _FakeMusicPlayer:
            guild.voice_client = player
            return player

        channel.connect = AsyncMock(side_effect=connect)
        invalidate_player = AsyncMock()

        with (
            patch.object(manager, "invalidate_player", invalidate_player),
            self.assertLogs(
                "stupidbot.features.music.runtime.connection",
                level="WARNING",
            ) as captured,
        ):
            result = await manager.join(guild, channel)

        self.assertEqual(
            result,
            (VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None),
        )
        invalidate_player.assert_awaited_once_with(player)
        warning = captured.records[0].getMessage()
        self.assertIn("context=fresh_connect_validation", warning)
        self.assertIn("player_stale=False", warning)
        self.assertIn("is_current_voice_client=True", warning)
        self.assertIn("player_connected=False", warning)
        self.assertIn("node_label=MAIN", warning)
        self.assertIn("node_in_pool=True", warning)
        self.assertIn("node_available=True", warning)

    async def test_connect_timeout_does_not_invalidate_node(self) -> None:
        guild = MagicMock(id=123, voice_client=None)
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.connect = AsyncMock(side_effect=TimeoutError("timed out"))
        ensure_available = AsyncMock(return_value=True)
        detach_failed_connect = AsyncMock()
        mark_node_unavailable = AsyncMock()

        with (
            patch.object(self.manager, "ensure_available", ensure_available),
            patch.object(
                self.manager,
                "_detach_voice_client_after_failed_connect",
                detach_failed_connect,
            ),
        ):
            result = await self.manager.join(guild, channel)

        self.assertEqual(result, (VoiceCheckResult.TIMEOUT, None))
        detach_failed_connect.assert_awaited_once_with(guild)
        mark_node_unavailable.assert_not_awaited()

    async def test_concurrent_join_same_guild_does_not_overlap_join_body(self) -> None:
        guild = MagicMock(id=123)
        channel = MagicMock(spec=discord.VoiceChannel)
        entered = asyncio.Event()
        release = asyncio.Event()
        second_entered = asyncio.Event()
        active = 0
        max_active = 0

        async def join_body(
            _guild: discord.Guild,
            _channel: discord.VoiceChannel | discord.StageChannel,
        ) -> tuple[VoiceCheckResult, None]:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            entered.set()
            await release.wait()
            active -= 1
            return VoiceCheckResult.SUCCESS, None

        async def second_join() -> tuple[
            VoiceCheckResult, discord.abc.GuildChannel | None
        ]:
            second_entered.set()
            return await self.manager.join(guild, channel)

        with patch.object(self.manager, "_join_unlocked", side_effect=join_body):
            first = asyncio.create_task(self.manager.join(guild, channel))
            await entered.wait()
            second = asyncio.create_task(second_join())
            await second_entered.wait()
            self.assertFalse(second.done())
            self.assertEqual(max_active, 1)
            release.set()

            first_result, second_result = await asyncio.gather(first, second)

        self.assertEqual(first_result, (VoiceCheckResult.SUCCESS, None))
        self.assertEqual(second_result, (VoiceCheckResult.SUCCESS, None))
        self.assertEqual(max_active, 1)

    async def test_join_propagates_unexpected_connect_failure(self) -> None:
        guild = MagicMock(id=123, voice_client=None)
        channel = MagicMock(spec=discord.VoiceChannel)
        error = RuntimeError("programming failure")
        channel.connect = AsyncMock(side_effect=error)

        with (
            patch.object(
                self.manager,
                "ensure_available",
                new=AsyncMock(return_value=True),
            ),
            self.assertRaises(RuntimeError) as raised,
        ):
            await self.manager.join(guild, channel)

        self.assertIs(raised.exception, error)

    async def test_join_translates_discord_client_failure(self) -> None:
        guild = MagicMock(id=123, voice_client=None)
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.connect = AsyncMock(
            side_effect=discord.ClientException("already connected")
        )
        detach = AsyncMock()

        with (
            patch.object(
                self.manager,
                "ensure_available",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                self.manager,
                "_detach_voice_client_after_failed_connect",
                detach,
            ),
        ):
            result = await self.manager.join(guild, channel)

        self.assertEqual(result, (VoiceCheckResult.CONNECTION_FAILED, None))
        detach.assert_awaited_once_with(guild)

    async def test_lazy_connect_logs_unexpected_failure_at_boundary(self) -> None:
        error = RuntimeError("programming failure")
        check_availability = AsyncMock(side_effect=error)

        with (
            patch.object(
                self.manager,
                "_check_availability",
                check_availability,
            ),
            self.assertLogs(connection_module.logger, level="ERROR") as captured,
        ):
            await self.manager._run_lazy_connect()

        check_availability.assert_awaited_once_with()
        self.assertEqual(len(captured.records), 1)

        exc_info = captured.records[0].exc_info
        if not exc_info:
            self.fail("Expected the original exception in the log record")

        self.assertIs(exc_info[1], error)

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_invalidate_player_is_local_to_the_passed_player(
        self, mock_pool_class: Any
    ) -> None:
        guild = MagicMock()
        node = MagicMock(label="ready", available=True)
        mock_pool = MagicMock(label_to_node={})
        mock_pool.nodes = [node]
        mock_pool.label_to_node = {"ready": node}
        mock_pool_class.return_value = mock_pool
        manager = ConnectionManager(self.bot)
        player: Any = _FakeMusicPlayer(guild, node)
        other_player = _FakeMusicPlayer(MagicMock(), node)

        async def assert_stale_before_detach(
            actual_guild: object, actual_player: object
        ) -> None:
            self.assertTrue(player.is_stale)
            self.assertIs(actual_guild, guild)
            self.assertIs(actual_player, player)
            self.assertFalse(other_player.is_stale)

        detach_stale_voice_client = AsyncMock(side_effect=assert_stale_before_detach)
        mark_node_unavailable = AsyncMock()

        with (
            patch.object(
                manager,
                "detach_stale_voice_client",
                detach_stale_voice_client,
            ),
        ):
            await manager.invalidate_player(_as_music_player(player))

        detach_stale_voice_client.assert_awaited_once_with(guild, player)
        mark_node_unavailable.assert_not_awaited()
        self.assertEqual(mock_pool.nodes, [node])
        self.assertIs(mock_pool.label_to_node["ready"], node)
        self.assertFalse(other_player.is_stale)

    async def test_join_move_transport_failure_uses_only_player_scope(
        self,
    ) -> None:
        guild = MagicMock(id=123)
        old_channel = MagicMock(spec=discord.VoiceChannel, id=100)
        new_channel = MagicMock(spec=discord.VoiceChannel, id=200)
        player = _FakeMusicPlayer(guild)
        move_to = AsyncMock(side_effect=aiohttp.ClientConnectionError("down"))
        guild.voice_client = player
        invalidate_node_and_players = AsyncMock()
        invalidate_player = AsyncMock()

        with (
            patch.object(player, "channel", old_channel, create=True),
            patch.object(player, "move_to", move_to, create=True),
            patch.object(self.manager, "is_player_usable", return_value=True),
            patch.object(self.manager, "invalidate_player", invalidate_player),
        ):
            result = await self.manager.join(guild, new_channel, allow_move=True)

        self.assertEqual(
            result,
            (VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None),
        )
        invalidate_player.assert_awaited_once_with(
            player,
            context="voice_move_io_failure",
            error="ClientConnectionError",
        )
        invalidate_node_and_players.assert_not_awaited()

    async def test_cancelled_move_releases_transition_ownership(self) -> None:
        guild = MagicMock(id=123)
        old_channel = MagicMock(spec=discord.VoiceChannel, id=100)
        new_channel = MagicMock(spec=discord.VoiceChannel, id=200)
        player = _FakeMusicPlayer(guild)
        guild.voice_client = player
        entered = asyncio.Event()

        async def move(_channel: discord.VoiceChannel, *, timeout: float) -> None:
            self.assertEqual(timeout, 5.0)
            entered.set()
            await asyncio.Event().wait()

        with (
            patch.object(player, "channel", old_channel, create=True),
            patch.object(player, "move_to", AsyncMock(side_effect=move), create=True),
            patch.object(self.manager, "is_player_usable", return_value=True),
        ):
            moving = asyncio.create_task(
                self.manager.join(guild, new_channel, allow_move=True)
            )
            await entered.wait()
            self.assertTrue(self.manager.is_transitioning(_as_music_player(player)))
            moving.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await moving
        self.assertFalse(self.manager.is_transitioning(_as_music_player(player)))

    async def test_move_timeout_uses_only_player_scope(self) -> None:
        guild = MagicMock(id=123)
        old_channel = MagicMock(spec=discord.VoiceChannel, id=100)
        new_channel = MagicMock(spec=discord.VoiceChannel, id=200)
        player = _FakeMusicPlayer(guild)
        move_to = AsyncMock(side_effect=TimeoutError("timed out"))
        guild.voice_client = player
        invalidate_node_and_players = AsyncMock()
        invalidate_player = AsyncMock()

        with (
            patch.object(player, "channel", old_channel, create=True),
            patch.object(player, "move_to", move_to, create=True),
            patch.object(self.manager, "is_player_usable", return_value=True),
            patch.object(self.manager, "invalidate_player", invalidate_player),
        ):
            result = await self.manager.join(guild, new_channel, allow_move=True)

        self.assertEqual(
            result,
            (VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None),
        )
        invalidate_player.assert_awaited_once_with(
            player,
            context="voice_move_io_failure",
            error="TimeoutError",
        )
        invalidate_node_and_players.assert_not_awaited()

    async def test_join_transport_failure_uses_only_player_scope(self) -> None:
        guild = MagicMock()
        player = _FakeMusicPlayer(guild)
        guild.voice_client = player
        invalidate_node_and_players = AsyncMock()
        invalidate_player = AsyncMock()

        with (
            patch.object(self.manager, "invalidate_player", invalidate_player),
        ):
            await self.manager._handle_join_io_failure(
                guild, aiohttp.ClientConnectionError("down")
            )

        invalidate_player.assert_awaited_once_with(
            player,
            context="voice_join_io_failure",
            error="ClientConnectionError",
        )
        invalidate_node_and_players.assert_not_awaited()

    async def test_move_race_invalidates_only_player(self) -> None:
        guild = MagicMock(id=123)
        old_channel = MagicMock(spec=discord.VoiceChannel)
        new_channel = MagicMock(spec=discord.VoiceChannel)
        player: Any = _FakeMusicPlayer(guild, MagicMock(available=True))
        invalidate_player = AsyncMock()
        mark_node_unavailable = AsyncMock()

        with (
            patch.object(player, "channel", old_channel, create=True),
            patch.object(self.manager, "is_player_usable", return_value=False),
            patch.object(self.manager, "invalidate_player", invalidate_player),
            self.assertLogs(
                "stupidbot.features.music.runtime.connection",
                level="WARNING",
            ) as captured,
        ):
            result = await self.manager._reuse_or_move_player(
                _as_music_player(player), new_channel
            )

        self.assertEqual(
            result,
            (VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None),
        )
        invalidate_player.assert_awaited_once_with(player)
        warning = captured.records[0].getMessage()
        self.assertIn("context=pre_move_validation", warning)
        self.assertIn("is_current_voice_client=False", warning)
        mark_node_unavailable.assert_not_awaited()

    async def test_move_that_loses_readiness_returns_unavailable(self) -> None:
        guild = MagicMock(id=123)
        old_channel = MagicMock(spec=discord.VoiceChannel)
        new_channel = MagicMock(spec=discord.VoiceChannel)
        player = _FakeMusicPlayer(guild, MagicMock(available=True))
        move_to = AsyncMock()
        invalidate_player = AsyncMock()

        with (
            patch.object(
                self.manager, "wait_voice_ready", new=AsyncMock(return_value=False)
            ),
            patch.object(player, "channel", old_channel, create=True),
            patch.object(player, "move_to", move_to, create=True),
            patch.object(
                self.manager,
                "is_player_usable",
                return_value=True,
            ),
            patch.object(
                self.manager,
                "invalidate_player",
                invalidate_player,
            ),
        ):
            result = await self.manager._reuse_or_move_player(
                _as_music_player(player), new_channel
            )

        self.assertEqual(
            result,
            (VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None),
        )
        move_to.assert_awaited_once_with(new_channel, timeout=5.0)
        invalidate_player.assert_awaited_once_with(player)

    async def test_disconnect_timeout_uses_only_player_scope(self) -> None:
        guild = MagicMock(id=123)
        player = _FakeMusicPlayer(guild, MagicMock())
        channel = MagicMock(spec=discord.VoiceChannel)
        disconnect = AsyncMock(side_effect=TimeoutError("timed out"))
        guild.voice_client = player
        invalidate_node_and_players = AsyncMock()
        invalidate_player = AsyncMock()

        with (
            patch.object(player, "channel", channel, create=True),
            patch.object(player, "disconnect", disconnect, create=True),
            patch.object(self.manager, "is_player_usable", return_value=True),
            patch.object(self.manager, "invalidate_player", invalidate_player),
        ):
            await self.manager.disconnect(guild, force=True)

        invalidate_player.assert_awaited_once_with(
            player,
            context="voice_disconnect_io_failure",
            error="TimeoutError",
        )
        invalidate_node_and_players.assert_not_awaited()

    async def test_disconnect_returns_true_without_voice_client(self) -> None:
        guild = MagicMock(id=123)
        guild.voice_client = None

        result = await self.manager.disconnect(guild)

        self.assertIs(result, True)

    async def test_disconnect_returns_true_when_disconnect_clears_cache(self) -> None:
        guild = MagicMock(id=123)
        voice_client = MagicMock(
            spec=discord.VoiceProtocol, channel=MagicMock(spec=discord.VoiceChannel)
        )
        guild.voice_client = voice_client

        async def disconnect(*, force: bool) -> None:
            self.assertTrue(force)
            guild.voice_client = None

        voice_client.disconnect = AsyncMock(side_effect=disconnect)

        result = await self.manager.disconnect(guild, force=True)

        self.assertIs(result, True)
        voice_client.disconnect.assert_awaited_once_with(force=True)
        voice_client.cleanup.assert_not_called()

    async def test_disconnect_returns_true_when_cleanup_clears_cache(self) -> None:
        guild = MagicMock(id=123)
        voice_client = MagicMock(
            spec=discord.VoiceProtocol, channel=MagicMock(spec=discord.VoiceChannel)
        )
        guild.voice_client = voice_client
        voice_client.disconnect = AsyncMock()
        voice_client.cleanup.side_effect = lambda: setattr(guild, "voice_client", None)

        result = await self.manager.disconnect(guild, force=True)

        self.assertIs(result, True)
        voice_client.disconnect.assert_awaited_once_with(force=True)
        voice_client.cleanup.assert_called_once()

    async def test_disconnect_returns_true_after_expected_lavalink_failure(
        self,
    ) -> None:
        guild = MagicMock(id=123)
        player = _FakeMusicPlayer(guild, MagicMock())
        guild.voice_client = player
        disconnect = AsyncMock(side_effect=mafic.HTTPNotFound("missing"))

        async def invalidate_player(
            _: MusicPlayer,
            **_kwargs: object,
        ) -> None:
            guild.voice_client = None

        with (
            patch.object(player, "disconnect", disconnect, create=True),
            patch.object(self.manager, "is_player_usable", return_value=True),
            patch.object(
                self.manager,
                "invalidate_player",
                AsyncMock(side_effect=invalidate_player),
            ) as invalidate,
        ):
            result = await self.manager.disconnect(guild, force=True)

        self.assertIs(result, True)
        disconnect.assert_awaited_once_with(force=True)
        invalidate.assert_awaited_once_with(
            player,
            context="voice_disconnect_io_failure",
            error="HTTPNotFound",
        )

    async def test_disconnect_returns_true_after_unexpected_failure_cleanup(
        self,
    ) -> None:
        guild = MagicMock(id=123)
        voice_client = MagicMock(
            spec=discord.VoiceProtocol, channel=MagicMock(spec=discord.VoiceChannel)
        )
        guild.voice_client = voice_client
        voice_client.disconnect = AsyncMock(side_effect=RuntimeError("failed"))

        async def detach(
            _guild: discord.Guild, _voice_client: discord.VoiceProtocol
        ) -> None:
            guild.voice_client = None

        with patch.object(
            self.manager,
            "detach_stale_voice_client",
            AsyncMock(side_effect=detach),
        ) as detach_stale:
            result = await self.manager.disconnect(guild, force=True)

        self.assertIs(result, True)
        detach_stale.assert_awaited_once_with(guild, voice_client)

    async def test_disconnect_returns_true_after_unusable_player_detach(
        self,
    ) -> None:
        guild = MagicMock(id=123)
        player = _FakeMusicPlayer(guild, MagicMock())
        guild.voice_client = player

        async def detach(_guild: discord.Guild, _player: MusicPlayer) -> None:
            guild.voice_client = None

        with (
            patch.object(self.manager, "is_player_usable", return_value=False),
            patch.object(
                self.manager,
                "_detach_unusable_player",
                AsyncMock(side_effect=detach),
            ) as detach_unusable,
        ):
            result = await self.manager.disconnect(guild, force=True)

        self.assertIs(result, True)
        detach_unusable.assert_awaited_once_with(guild, player)

    async def test_disconnect_returns_false_when_cleanup_keeps_voice_client(
        self,
    ) -> None:
        guild = MagicMock(id=123)
        voice_client = MagicMock(
            spec=discord.VoiceProtocol, channel=MagicMock(spec=discord.VoiceChannel)
        )
        guild.voice_client = voice_client
        voice_client.disconnect = AsyncMock()

        result = await self.manager.disconnect(guild, force=True)

        self.assertIs(result, False)
        self.assertIs(guild.voice_client, voice_client)

    async def test_disconnect_returns_false_when_voice_client_is_replaced(
        self,
    ) -> None:
        guild = MagicMock(id=123)
        old_client = MagicMock(
            spec=discord.VoiceProtocol, channel=MagicMock(spec=discord.VoiceChannel)
        )
        new_client = MagicMock(
            spec=discord.VoiceProtocol, channel=MagicMock(spec=discord.VoiceChannel)
        )
        guild.voice_client = old_client

        async def disconnect(*, force: bool) -> None:
            self.assertTrue(force)
            guild.voice_client = new_client

        def destructive_old_cleanup() -> None:
            guild.voice_client = None

        old_client.disconnect = AsyncMock(side_effect=disconnect)
        old_client.cleanup.side_effect = destructive_old_cleanup

        result = await self.manager.disconnect(guild, force=True)

        self.assertIs(result, False)
        self.assertIs(guild.voice_client, new_client)
        old_client.disconnect.assert_awaited_once_with(force=True)
        old_client.cleanup.assert_not_called()

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_stale_player_is_unusable_even_when_node_available(
        self, mock_pool_class: Any
    ) -> None:
        guild = MagicMock(id=123)
        node = MagicMock(available=True)
        mock_pool = MagicMock(label_to_node={})
        mock_pool.nodes = [node]
        mock_pool_class.return_value = mock_pool
        manager = ConnectionManager(self.bot)
        player = _FakeMusicPlayer(guild, node)
        player.mark_stale()
        guild.voice_client = player
        self.bot.get_guild.return_value = guild

        with self.assertNoLogs(
            "stupidbot.features.music.runtime.connection",
            level="WARNING",
        ):
            result = manager.is_player_usable(player)

        self.assertFalse(result)

        with self.assertLogs(
            "stupidbot.features.music.runtime.connection",
            level="WARNING",
        ) as captured:
            current = manager.get_player(
                guild.id,
                failure_context="successful_join_missing_player",
            )

        self.assertIsNone(current)
        warning = captured.records[0].getMessage()
        self.assertIn("player_stale=True", warning)
        self.assertIn("is_current_voice_client=True", warning)
        self.assertIn("player_connected=True", warning)
        self.assertIn("node_in_pool=True", warning)

    async def test_detach_marks_player_stale_when_remote_disconnect_fails(
        self,
    ) -> None:
        guild = MagicMock()
        player = _FakeMusicPlayer(guild)
        guild.voice_client = player
        disconnect = AsyncMock(side_effect=mafic.HTTPNotFound("missing"))
        cleanup = MagicMock()
        guild.change_voice_state = AsyncMock()

        with (
            patch.object(player, "disconnect", disconnect, create=True),
            patch.object(player, "cleanup", cleanup, create=True),
        ):
            await self.manager.detach_stale_voice_client(
                guild, cast(discord.VoiceProtocol, cast(object, player))
            )

        self.assertTrue(player.is_stale)
        disconnect.assert_awaited_once_with(force=True)
        guild.change_voice_state.assert_awaited_once_with(channel=None)
        cleanup.assert_called_once()

    async def test_invalidate_player_disconnects_current_once_without_repeat_cleanup(
        self,
    ) -> None:
        guild = MagicMock()
        player: Any = _FakeMusicPlayer(guild)
        guild.voice_client = player

        async def disconnect_current(*, force: bool) -> None:
            self.assertTrue(force)
            guild.voice_client = None

        disconnect = AsyncMock(side_effect=disconnect_current)
        cleanup = MagicMock()
        guild.change_voice_state = AsyncMock()

        with (
            patch.object(player, "disconnect", disconnect, create=True),
            patch.object(player, "cleanup", cleanup, create=True),
        ):
            await self.manager.invalidate_player(_as_music_player(player))

        self.assertTrue(player.is_stale)
        disconnect.assert_awaited_once_with(force=True)
        guild.change_voice_state.assert_not_awaited()
        cleanup.assert_not_called()

    async def test_invalidate_player_skips_client_absent_from_guild_cache(self) -> None:
        guild = MagicMock()
        player: Any = _FakeMusicPlayer(guild)
        guild.voice_client = None
        disconnect = AsyncMock()
        cleanup = MagicMock()
        guild.change_voice_state = AsyncMock()

        with (
            patch.object(player, "disconnect", disconnect, create=True),
            patch.object(player, "cleanup", cleanup, create=True),
        ):
            await self.manager.invalidate_player(_as_music_player(player))

        self.assertTrue(player.is_stale)
        disconnect.assert_not_awaited()
        guild.change_voice_state.assert_not_awaited()
        cleanup.assert_not_called()

    async def test_invalidate_old_player_preserves_new_voice_client(self) -> None:
        guild = MagicMock()
        old_player: Any = _FakeMusicPlayer(guild)
        new_player = _FakeMusicPlayer(guild)
        guild.voice_client = new_player
        disconnect = AsyncMock()
        cleanup = MagicMock()
        guild.change_voice_state = AsyncMock()

        with (
            patch.object(old_player, "disconnect", disconnect, create=True),
            patch.object(old_player, "cleanup", cleanup, create=True),
        ):
            await self.manager.invalidate_player(_as_music_player(old_player))

        self.assertTrue(old_player.is_stale)
        self.assertIs(guild.voice_client, new_player)
        disconnect.assert_not_awaited()
        guild.change_voice_state.assert_not_awaited()
        cleanup.assert_not_called()

    async def test_disconnect_suppresses_http_not_found_and_cleans_local_state(
        self,
    ) -> None:
        guild = MagicMock()
        guild.id = 123
        player = _FakeMusicPlayer(guild)
        disconnect = AsyncMock(side_effect=mafic.HTTPNotFound("missing"))
        cleanup = MagicMock()
        channel = MagicMock()
        guild.voice_client = player
        guild.change_voice_state = AsyncMock()
        self.bot.get_guild.return_value = guild

        with (
            patch.object(player, "channel", channel, create=True),
            patch.object(player, "disconnect", disconnect, create=True),
            patch.object(player, "cleanup", cleanup, create=True),
        ):
            await self.manager.disconnect(guild, force=True)

        disconnect.assert_awaited_once_with(force=True)
        guild.change_voice_state.assert_awaited_once_with(channel=None)
        cleanup.assert_called_once()

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_repeated_ensure_available_uses_retry_cooldown(
        self, mock_pool_class: Any
    ) -> None:
        mock_pool_instance = MagicMock(label_to_node={})
        mock_pool_instance.nodes = []
        mock_pool_instance.create_node = AsyncMock(
            side_effect=aiohttp.ClientConnectionError("down")
        )
        mock_pool_class.return_value = mock_pool_instance
        manager = ConnectionManager(self.bot)

        first = await manager.ensure_available()
        second = await manager.ensure_available()

        self.assertFalse(first)
        self.assertFalse(second)
        mock_pool_instance.create_node.assert_awaited_once()

    async def test_retry_cooldown_logs_last_error_and_remaining_delay(self) -> None:
        self.manager._last_connect_error = "ClientConnectorError"
        self.manager._next_connect_retry_at = 105.5

        with (
            patch(
                "stupidbot.features.music.runtime.connection.time.monotonic",
                return_value=100.0,
            ),
            self.assertLogs(
                "stupidbot.features.music.runtime.connection",
                level="DEBUG",
            ) as captured,
        ):
            result = await self.manager.ensure_available()

        self.assertFalse(result)
        message = captured.records[0].getMessage()
        self.assertIn("last_connect_error=ClientConnectorError", message)
        self.assertIn("retry_in_seconds=5.5", message)

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_ensure_available_retries_after_cooldown(
        self, mock_pool_class: Any
    ) -> None:
        mock_pool_instance = MagicMock(label_to_node={})
        mock_pool_instance.nodes = []
        mock_pool_instance.create_node = AsyncMock(
            side_effect=aiohttp.ClientConnectionError("down")
        )
        mock_pool_class.return_value = mock_pool_instance
        manager = ConnectionManager(self.bot)

        await manager.ensure_available()
        manager._next_connect_retry_at = 0.0
        await manager.ensure_available()

        self.assertEqual(mock_pool_instance.create_node.await_count, 2)

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_initialize_raises_safe_message_after_failed_node_creation(
        self, mock_pool_class: Any
    ) -> None:
        mock_pool_instance = MagicMock(label_to_node={})
        mock_pool_instance.nodes = []
        mock_pool_instance.create_node = AsyncMock(
            side_effect=aiohttp.ClientConnectionError("localhost connection failed")
        )
        mock_pool_class.return_value = mock_pool_instance
        manager = ConnectionManager(self.bot)

        with self.assertRaisesRegex(
            NodeNotConnectedError,
            MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
        ) as ctx:
            await manager.initialize()

        self.assertNotIn("ClientConnectorError", str(ctx.exception))
        self.assertNotIn("localhost", str(ctx.exception))
        mock_pool_instance.create_node.assert_awaited_once()

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_start_lazy_connect_schedules_one_background_attempt(
        self, mock_pool_class: Any
    ) -> None:
        mock_pool_instance = MagicMock(label_to_node={})
        mock_pool_instance.nodes = []
        mock_pool_instance.close = AsyncMock()
        mock_pool_class.return_value = mock_pool_instance
        manager = ConnectionManager(self.bot)
        check_availability = AsyncMock(
            side_effect=(
                _AvailabilityResult.RETRY_LATER,
                _AvailabilityResult.RETRY_LATER,
                _AvailabilityResult.READY,
            )
        )
        manager._next_connect_retry_at = 105.0
        sleep = AsyncMock()

        def keep_one_bootstrap_task(_delay: float) -> None:
            for _ in range(5):
                manager.start_lazy_connect()
                self.assertIs(manager._lazy_connect_task, task)

        sleep.side_effect = keep_one_bootstrap_task
        with (
            patch.object(manager, "_check_availability", check_availability),
            patch.object(time, "monotonic", return_value=100.0),
            patch.object(asyncio, "sleep", sleep),
        ):
            manager.start_lazy_connect()
            task = manager._lazy_connect_task
            self.assertIsNotNone(task)
            for _ in range(5):
                manager.start_lazy_connect()
                self.assertIs(manager._lazy_connect_task, task)
            if task is None:
                self.fail("Bootstrap task was not scheduled")
            await task

        self.assertEqual(check_availability.await_count, 3)
        self.assertEqual(sleep.await_args_list, [call(5.0), call(5.0)])
        await manager.cleanup()
        mock_pool_instance.close.assert_awaited_once()

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_cleanup_cancels_pending_lazy_connect(
        self, mock_pool_class: Any
    ) -> None:
        mock_pool_instance = MagicMock(label_to_node={})
        mock_pool_instance.nodes = []
        mock_pool_instance.close = AsyncMock()
        mock_pool_class.return_value = mock_pool_instance
        manager = ConnectionManager(self.bot)
        started = asyncio.Event()

        async def wait_forever() -> None:
            started.set()
            await asyncio.Future()

        initialize = AsyncMock(side_effect=wait_forever)

        with patch.object(manager, "initialize", initialize):
            manager.start_lazy_connect()
            await asyncio.wait_for(started.wait(), 2)
            await manager.cleanup()

        self.assertIsNone(manager._lazy_connect_task)
        mock_pool_instance.close.assert_awaited_once()

    @patch("stupidbot.features.music.runtime.connection.mafic.NodePool")
    async def test_remove_or_close_removes_registered_unavailable_node(
        self, mock_pool_class: Any
    ) -> None:
        node = MagicMock(label="down", available=False)
        node.close = AsyncMock()
        mock_pool_instance = MagicMock(label_to_node={})
        mock_pool_instance.nodes = []
        mock_pool_instance.label_to_node = {"down": node}
        mock_pool_instance.remove_node = AsyncMock()
        mock_pool_class.return_value = mock_pool_instance
        manager = ConnectionManager(self.bot)

        await manager._remove_or_close_node(node)

        mock_pool_instance.remove_node.assert_awaited_once_with(
            node, transfer_players=False
        )
        node.close.assert_not_awaited()

    async def test_failed_pool_removal_escalates_to_close(self) -> None:
        node = MagicMock(label="old", available=False, close=AsyncMock())
        started, release = asyncio.Event(), asyncio.Event()

        async def remove_node(_node: object, *, transfer_players: bool) -> None:
            self.assertFalse(transfer_players)
            started.set()
            await release.wait()
            raise RuntimeError("player teardown failed")

        mock_pool = MagicMock(
            label_to_node={"old": node},
            remove_node=AsyncMock(side_effect=remove_node),
        )
        self.manager.pool = mock_pool

        removing = asyncio.create_task(self.manager._remove_or_close_node(node))
        try:
            await asyncio.wait_for(started.wait(), 1.0)
            self.assertFalse(removing.done())
        finally:
            release.set()
        await asyncio.wait_for(removing, 2.0)

        mock_pool.remove_node.assert_awaited_once_with(node, transfer_players=False)
        node.close.assert_awaited()

    async def test_drain_skips_replaced_and_transferred_players(self) -> None:
        node = MagicMock(label="old")
        replacement = MagicMock(label="ready")
        replaced_guild = MagicMock(id=1)
        replaced = _FakeMusicPlayer(replaced_guild, node)
        replaced_guild.voice_client = MagicMock()
        transferred_guild = MagicMock(id=2)
        transferred = _FakeMusicPlayer(transferred_guild, replacement)
        transferred_guild.voice_client = transferred
        replaced_disconnect = AsyncMock()
        transferred_disconnect = AsyncMock()
        replaced.disconnect = replaced_disconnect
        transferred.disconnect = transferred_disconnect

        await self.manager._drain_node_players(
            (_as_music_player(replaced), _as_music_player(transferred)), node
        )

        replaced_disconnect.assert_not_awaited()
        transferred_disconnect.assert_not_awaited()

    async def test_drain_waits_for_started_teardown_without_restarting(self) -> None:
        node = MagicMock(label="old")
        player = _FakeMusicPlayer(MagicMock(id=1), None)
        started, release = asyncio.Event(), asyncio.Event()

        async def pending_teardown() -> None:
            started.set()
            await release.wait()

        task = asyncio.create_task(pending_teardown())
        player._disconnect_task = task
        player_disconnect = AsyncMock()
        player.disconnect = player_disconnect

        draining = asyncio.create_task(
            self.manager._drain_node_players((_as_music_player(player),), node)
        )
        try:
            await asyncio.wait_for(started.wait(), 1.0)
            self.assertFalse(draining.done())
        finally:
            release.set()

        await asyncio.wait_for(draining, 1.0)
        player_disconnect.assert_not_awaited()

    async def test_failed_started_teardown_is_logged_and_other_players_finish(
        self,
    ) -> None:
        node = MagicMock(label="old")
        failed = MagicMock(spec=mafic.Player, disconnect_started=True)
        failed.wait_for_disconnect = AsyncMock(side_effect=RuntimeError("failed"))
        current = MagicMock(spec=mafic.Player, disconnect_started=False)
        current.assigned_node = node
        current.guild = MagicMock()
        current.guild.voice_client = current
        current.disconnect = AsyncMock()

        with self.assertLogs(connection_module.logger, level="DEBUG") as captured:
            await self.manager._drain_node_players((failed, current), node)

        failed.wait_for_disconnect.assert_awaited_once()
        current.disconnect.assert_awaited_once_with(force=True)
        self.assertEqual(len(captured.records), 1)
        self.assertIsNotNone(captured.records[0].exc_info)

    async def test_cancelled_close_of_removed_node_still_closes(self) -> None:
        node = MagicMock(label="old", available=False, close=AsyncMock())
        node.quiesce = AsyncMock()
        player = _FakeMusicPlayer(MagicMock(id=1), node)
        player.guild.voice_client = player
        node.players = [player]
        started, release = asyncio.Event(), asyncio.Event()

        async def pending_disconnect(*, force: bool) -> None:
            self.assertTrue(force)
            started.set()
            await release.wait()

        player.disconnect = AsyncMock(side_effect=pending_disconnect)
        self.manager.pool = MagicMock(nodes=[], label_to_node={})

        closing = asyncio.create_task(self.manager._remove_or_close_node(node))
        try:
            await asyncio.wait_for(started.wait(), 1.0)
            closing.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()

        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 1.0)
        # Escalation and the finishing cleanup may both close; close is idempotent.
        self.assertGreaterEqual(node.close.await_count, 1)

    async def test_cleanup_failure_after_timeout_is_logged_and_node_closed(
        self,
    ) -> None:
        node = MagicMock(label="old", available=False, close=AsyncMock())
        self.manager.pool = MagicMock(nodes=[], label_to_node={})
        started, close_started, release = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        deadline = asyncio.timeout(None)

        async def fail_cleanup(*_args: object, **_kwargs: object) -> None:
            started.set()
            await release.wait()
            raise RuntimeError("cleanup failed")

        async def close_node(_node: object) -> None:
            close_started.set()

        with (
            patch.object(self.manager, "_cleanup_node", side_effect=fail_cleanup),
            patch.object(self.manager, "_close_failed_node", side_effect=close_node),
            patch.object(asyncio, "timeout", return_value=deadline),
            self.assertLogs(connection_module.logger, level="DEBUG") as captured,
        ):
            removing = asyncio.create_task(self.manager._remove_or_close_node(node))
            try:
                await asyncio.wait_for(started.wait(), 1.0)
                deadline.reschedule(asyncio.get_running_loop().time())
                await asyncio.wait_for(close_started.wait(), 1.0)
            finally:
                release.set()
            await asyncio.wait_for(removing, 1.0)

        self.assertTrue(close_started.is_set())
        self.assertTrue(
            any(
                record.getMessage() == "Escalated cleanup of Lavalink node old failed"
                and record.exc_info is not None
                for record in captured.records
            )
        )

    async def test_late_cleanup_failure_is_owned_and_logged(self) -> None:
        node = MagicMock(label="old", available=False, close=AsyncMock())
        self.manager.pool = MagicMock(nodes=[], label_to_node={})
        started, release, reported = asyncio.Event(), asyncio.Event(), asyncio.Event()
        cleanup_tasks: list[asyncio.Task[None]] = []

        async def stuck_cleanup(*_args: object, **_kwargs: object) -> None:
            task = asyncio.current_task()
            if task is None:
                self.fail("Cleanup is not running in a task")
            cleanup_tasks.append(task)
            started.set()
            await release.wait()
            raise RuntimeError("late cleanup failure")

        with (
            patch.object(self.manager, "_cleanup_node", side_effect=stuck_cleanup),
            patch.object(config, "LAVALINK_CLEANUP_TIMEOUT", 0.05),
            patch.object(config, "LAVALINK_CLEANUP_GRACE", 0.05),
            self.assertLogs(connection_module.logger, level="DEBUG") as captured,
        ):
            try:
                removing = asyncio.create_task(self.manager._remove_or_close_node(node))
                await asyncio.wait_for(started.wait(), 1.0)
                await asyncio.wait_for(removing, 2.0)

                node.close.assert_awaited_once()
                (cleanup,) = cleanup_tasks
                self.assertIn(cleanup, connection_module._pending_node_tasks)
                cleanup.add_done_callback(lambda _task: reported.set())
                messages = [record.getMessage() for record in captured.records]
                self.assertTrue(
                    any(
                        "still running after escalation" in message
                        for message in messages
                    ),
                    messages,
                )
            finally:
                release.set()
            await asyncio.wait_for(reported.wait(), 1.0)
            warnings = [
                record
                for record in captured.records
                if record.getMessage()
                == "Late Lavalink cleanup failed resource=old error=RuntimeError"
            ]
            self.assertEqual(len(warnings), 1)
            self.assertIsNone(warnings[0].exc_info)
            self.assertTrue(
                any(
                    record.exc_info
                    and str(record.exc_info[1]) == "late cleanup failure"
                    for record in captured.records
                )
            )

    async def test_stalled_close_is_bounded_with_or_without_cancellation(self) -> None:
        async def stall(
            started: asyncio.Event,
            release: asyncio.Event,
            finished: asyncio.Event,
            owners: list[asyncio.Task[None]],
            *_args: object,
            **_kwargs: object,
        ) -> None:
            task = asyncio.current_task()
            if task is None:
                self.fail("Cleanup is not running in a task")
            owners.append(task)
            started.set()
            await release.wait()
            finished.set()

        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                cleanup_started, close_started, release = (
                    asyncio.Event(),
                    asyncio.Event(),
                    asyncio.Event(),
                )
                cleanup_finished, close_finished = asyncio.Event(), asyncio.Event()
                owners: list[asyncio.Task[None]] = []
                reported = [asyncio.Event(), asyncio.Event()]

                node = MagicMock(
                    label="old",
                    available=False,
                    close=AsyncMock(
                        side_effect=partial(
                            stall, close_started, release, close_finished, owners
                        )
                    ),
                )
                self.manager.pool = MagicMock(nodes=[], label_to_node={})
                with (
                    patch.object(
                        self.manager,
                        "_cleanup_node",
                        side_effect=partial(
                            stall, cleanup_started, release, cleanup_finished, owners
                        ),
                    ),
                    patch.object(config, "LAVALINK_CLEANUP_TIMEOUT", 0.05),
                    patch.object(config, "LAVALINK_CLEANUP_GRACE", 0.05),
                ):
                    try:
                        removing = asyncio.create_task(
                            self.manager._remove_or_close_node(node)
                        )
                        await asyncio.wait_for(cleanup_started.wait(), 1.0)
                        if cancel:
                            removing.cancel()
                        await asyncio.wait_for(close_started.wait(), 1.0)
                        if cancel:
                            removing.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(removing, 2.0)
                        else:
                            await asyncio.wait_for(removing, 2.0)
                        self.assertEqual(len(owners), 2)
                        self.assertTrue(
                            set(owners).issubset(connection_module._pending_node_tasks)
                        )
                        for task, event in zip(owners, reported, strict=True):
                            task.add_done_callback(
                                lambda _task, ready=event: ready.set()
                            )
                    finally:
                        release.set()
                    await asyncio.wait_for(cleanup_finished.wait(), 1.0)
                    await asyncio.wait_for(close_finished.wait(), 1.0)
                    for event in reported:
                        await asyncio.wait_for(event.wait(), 1.0)
                    self.assertTrue(
                        set(owners).isdisjoint(connection_module._pending_node_tasks)
                    )

    async def test_late_cleanup_survives_manager_disposal(self) -> None:
        started = asyncio.Event()
        cleanup_tasks: list[asyncio.Task[None]] = []

        async def stalled_cleanup(*_args: object, **_kwargs: object) -> None:
            task = asyncio.current_task()
            if task is None:
                self.fail("Cleanup is not running in a task")
            cleanup_tasks.append(task)
            started.set()
            await asyncio.Event().wait()

        manager = ConnectionManager(MagicMock())
        manager.pool = MagicMock(nodes=[], label_to_node={})
        node = MagicMock(label="old", available=False, close=AsyncMock())
        with (
            patch.object(manager, "_cleanup_node", side_effect=stalled_cleanup),
            patch.object(config, "LAVALINK_CLEANUP_TIMEOUT", 0.05),
            patch.object(config, "LAVALINK_CLEANUP_GRACE", 0.05),
        ):
            removing = asyncio.create_task(manager._remove_or_close_node(node))
            await asyncio.wait_for(started.wait(), 1.0)
            await asyncio.wait_for(removing, 2.0)

        (cleanup,) = cleanup_tasks
        self.assertIn(cleanup, connection_module._pending_node_tasks)
        task_ref = weakref.ref(cleanup)
        manager_ref = weakref.ref(manager)
        cleanup_tasks.clear()
        del cleanup, manager
        gc.collect()
        self.assertIsNone(manager_ref())
        cleanup = task_ref()
        if cleanup is None:
            self.fail("Late cleanup was collected before it finished")
        cleanup.cancel()
        await asyncio.gather(cleanup, return_exceptions=True)


class TestNodeLifecycleRecovery(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self) -> None:
        self.bot = _DispatchBot()
        self.manager = ConnectionManager(cast(Any, self.bot))
        ui = MagicMock()
        ui.controller.destroy_for_guild = AsyncMock()
        self.handlers = VoiceLifecycleHandlers(
            cast(Any, self.bot),
            self.manager,
            StateManager(),
            ui,
            MagicMock(),
        )
        self.handlers.setup()
        self.server: TestServer | None = None
        self.websocket_attempts = 0
        self.connections: list[web.WebSocketResponse] = []
        self.reject_connections = False
        self.delay_ready = False
        self.close_first = True
        self.ready_release = asyncio.Event()
        self.second_connected = asyncio.Event()

    @override
    async def asyncTearDown(self) -> None:
        self.ready_release.set()
        await self.handlers.cleanup()
        await self.manager.cleanup()
        if self.server is not None:
            await self.server.close()

    async def _websocket_handler(self, request: web.Request) -> web.WebSocketResponse:
        self.websocket_attempts += 1
        if self.reject_connections:
            raise web.HTTPServiceUnavailable
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        if self.close_first and self.websocket_attempts == 1:
            await ws.close()
            return ws
        self.second_connected.set()
        if self.delay_ready:
            await self.ready_release.wait()
        await ws.send_json({"op": "ready", "resumed": True, "sessionId": "s2"})
        self.connections.append(ws)
        async for _message in ws:
            pass
        return ws

    async def _start_server(
        self,
        *,
        close_first: bool = True,
        get_players: Callable[[web.Request], Awaitable[web.StreamResponse]]
        | None = None,
        delete_player: Callable[[web.Request], Awaitable[web.StreamResponse]]
        | None = None,
        patch_player: Callable[[web.Request], Awaitable[web.StreamResponse]]
        | None = None,
    ) -> int:
        async def version(_request: web.Request) -> web.Response:
            return web.Response(text="4.2.2")

        async def players(_request: web.Request) -> web.Response:
            return web.json_response([])

        self.close_first = close_first
        app = web.Application()
        app.router.add_get("/version", version)
        app.router.add_get("/v4/websocket", self._websocket_handler)
        app.router.add_get("/v4/sessions/s2/players", get_players or players)
        if delete_player is not None:
            app.router.add_delete("/v4/sessions/s2/players/{guild_id}", delete_player)
        if patch_player is not None:
            app.router.add_patch(
                "/v4/sessions/{session_id}/players/{guild_id}", patch_player
            )
        self.server = TestServer(app)
        await self.server.start_server()
        port = self.server.make_url("/").port
        if port is None:
            self.fail("Test server has no port")
        return port

    @contextlib.asynccontextmanager
    async def _lavalink_config(self, port: int) -> AsyncGenerator[None]:
        server = self.server
        if server is None:
            self.fail("Test server is not running")
        with (
            patch.object(config, "LAVALINK_HOST", server.host),
            patch.object(config, "LAVALINK_PORT", port),
            patch.object(config, "LAVALINK_PASSWORD", "test-password"),
            patch.object(config, "LAVALINK_NODE_LABEL", "MAIN"),
            patch.object(config, "LAVALINK_SECURE", False),
            patch.object(config, "LAVALINK_CONNECT_TIMEOUT", 10.0),
            patch.object(mafic.node, "ExponentialBackoff", _ZeroBackoff),
        ):
            yield

    async def _wait_for_dispatch(self) -> None:
        while self.bot.tasks:
            await asyncio.gather(*tuple(self.bot.tasks), return_exceptions=True)
            await asyncio.sleep(0)

    async def _wait_until(
        self, predicate: Callable[[], bool], *, timeout: float = 2.0
    ) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("Condition was not met before the deadline")
            await asyncio.sleep(0.01)

    def _attach_player(
        self, node: mafic.Node[discord.Client]
    ) -> mafic.Player[discord.Client]:
        guild = MagicMock(id=123)
        guild.change_voice_state = AsyncMock()
        channel = MagicMock(spec=discord.VoiceChannel, id=10)
        channel.guild = guild
        channel._get_voice_client_key.return_value = (guild.id, 0)
        player = mafic.Player(cast(Any, self.bot), channel, node=node)
        guild.voice_client = player
        node.add_player(guild.id, player)
        return player

    async def test_stale_unavailable_does_not_remove_recovered_node(self) -> None:
        port = await self._start_server()
        async with self._lavalink_config(port):
            await self.manager.initialize()
            node = self.manager.pool.label_to_node["MAIN"]
            await self._wait_for_dispatch()

        self.assertTrue(node.available)
        self.assertTrue(self.manager.has_ready_node())
        self.assertIs(self.manager.pool.label_to_node.get("MAIN"), node)
        self.assertIsNone(self.manager._last_connect_error)
        self.assertEqual(self.websocket_attempts, 2)

    async def test_shutdown_during_connect_drains_and_closes_node(self) -> None:
        self.delay_ready = True
        port = await self._start_server()
        async with self._lavalink_config(port):
            initializing = asyncio.create_task(self.manager.initialize())
            await asyncio.wait_for(self.second_connected.wait(), 2.0)
            closing = asyncio.create_task(self.manager.cleanup())
            await asyncio.sleep(0)
            self.assertFalse(closing.done())

            self.ready_release.set()
            await asyncio.wait_for(initializing, 2.0)
            await asyncio.wait_for(closing, 2.0)

        self.assertFalse(self.manager._init_lock.locked())
        self.assertFalse(self.manager.has_ready_node())
        self.assertTrue(
            all(not node.available for node in self.manager.pool.label_to_node.values())
        )

    async def test_lavalink_rest_request_obeys_configured_timeout(self) -> None:
        request_started, release = asyncio.Event(), asyncio.Event()

        async def delete_player(_request: web.Request) -> web.Response:
            request_started.set()
            await release.wait()
            return web.Response(status=204)

        port = await self._start_server(close_first=False, delete_player=delete_player)
        async with self._lavalink_config(port):
            with patch.object(config, "LAVALINK_HTTP_TIMEOUT", 1.0):
                await self.manager.initialize()
            node = self.manager.pool.label_to_node["MAIN"]
            request = asyncio.create_task(node.destroy(123))
            try:
                await asyncio.wait_for(request_started.wait(), 3.0)
                done, _ = await asyncio.wait({request}, timeout=5.0)
                self.assertIn(request, done)
                with self.assertRaises(TimeoutError):
                    await request
            finally:
                release.set()
                if not request.done():
                    await request

    async def test_unknown_delete_survives_local_disconnect_and_blocks_same_slot(
        self,
    ) -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def delete(_request: web.Request) -> web.Response:
            entered.set()
            await release.wait()
            return web.Response(status=204)

        port = await self._start_server(close_first=False, delete_player=delete)
        async with self._lavalink_config(port):
            with patch.object(config, "LAVALINK_HTTP_TIMEOUT", 0.3):
                await self.manager.initialize()
            node = self.manager.pool.label_to_node["MAIN"]
            player = self._attach_player(node)
            leaving = asyncio.create_task(player.disconnect(force=True))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await asyncio.wait_for(asyncio.shield(leaving), 2)
                # Mafic completes local teardown despite the unanswered DELETE.
                channel = player.channel
                self.assertIsNone(node.get_player(123))
                self.assertTrue(self.manager.slot_uncertain(123, "s2"))
                self.assertFalse(self.manager.slot_uncertain(456, "s2"))
                with patch.object(
                    self.manager, "_connect_new_player", new=AsyncMock()
                ) as join:
                    self.assertIsInstance(channel, discord.VoiceChannel)
                    if not isinstance(channel, discord.VoiceChannel):
                        self.fail("Fixture must use a voice channel")
                    with patch.object(player.guild, "voice_client", None):
                        result, _ = await self.manager.join(player.guild, channel)
                    self.assertIs(result, VoiceCheckResult.RECOVERING)
                    join.assert_not_awaited()
            finally:
                release.set()
                await leaving

    async def test_patch_refusal_allows_retry_and_unknown_status_blocks_it(
        self,
    ) -> None:
        statuses = iter((400, 429))
        observed: list[int] = []

        async def patch_player(_request: web.Request) -> web.Response:
            status = next(statuses, 200)
            observed.append(status)
            return web.Response(status=status)

        port = await self._start_server(close_first=False, patch_player=patch_player)
        async with self._lavalink_config(port):
            await self.manager.initialize()
            node = self.manager.pool.label_to_node["MAIN"]
            with self.assertRaises(mafic.HTTPBadRequest):
                await node.update(guild_id=123, volume=37)
            self.assertFalse(self.manager.slot_uncertain(123, "s2"))
            with self.assertRaises(mafic.HTTPException) as failure:
                await node.update(guild_id=123, volume=40)
            self.assertEqual(failure.exception.status, 429)
            self.assertTrue(self.manager.slot_uncertain(123, "s2"))
            with self.assertRaises(mafic.errors.RequestNotSent):
                await node.update(guild_id=123, volume=50)
            self.assertEqual(observed, [400, 429])

    async def test_unknown_patch_blocks_only_its_guild_and_remote_session(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        seen: list[tuple[str, str]] = []

        async def patch_player(request: web.Request) -> web.Response:
            slot = request.match_info["session_id"], request.match_info["guild_id"]
            seen.append(slot)
            if slot == ("s2", "123"):
                entered.set()
                await release.wait()
            return web.json_response({})

        port = await self._start_server(close_first=False, patch_player=patch_player)
        async with self._lavalink_config(port):
            await self.manager.initialize()
            node = self.manager.pool.label_to_node["MAIN"]
            launch = asyncio.create_task(node.update(guild_id=123, volume=37))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                launch.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await launch
                with self.assertRaises(mafic.errors.RequestNotSent):
                    await node.update(guild_id=123, volume=40)
                await node.update(guild_id=456, volume=40)
                node._session_id = "fresh"
                await node.update(guild_id=123, volume=40)
                self.assertEqual(seen, [("s2", "123"), ("s2", "456"), ("fresh", "123")])
            finally:
                release.set()

    async def test_removal_cancels_reconnect_sync_teardown(self) -> None:
        voice_started, voice_release = asyncio.Event(), asyncio.Event()
        sync_started, sync_release = asyncio.Event(), asyncio.Event()
        block_sync = False

        async def change_voice_state(**_kwargs: object) -> None:
            voice_started.set()
            await voice_release.wait()

        async def get_players(_request: web.Request) -> web.Response:
            if block_sync:
                sync_started.set()
                await sync_release.wait()
            return web.json_response([])

        port = await self._start_server(close_first=False, get_players=get_players)
        async with self._lavalink_config(port):
            await self.manager.initialize()
            node = self.manager.pool.label_to_node["MAIN"]
            player = self._attach_player(node)
            player.guild.change_voice_state = AsyncMock(side_effect=change_voice_state)
            await self.handlers.cleanup()
            ws = node._ws
            if ws is None:
                self.fail("Node websocket is not connected")

            block_sync = True
            removing: asyncio.Task[None] | None = None
            try:
                await ws.close()
                await asyncio.wait_for(sync_started.wait(), 2.0)
                connect_task = node._connect_task
                if connect_task is None:
                    self.fail("Node reconnect did not start")
                self.assertFalse(connect_task.done())

                removing = asyncio.create_task(self.manager._remove_or_close_node(node))
                await asyncio.wait_for(voice_started.wait(), 2.0)
                self.assertTrue(connect_task.cancelled())
                self.assertIsNone(node._connect_task)
                self.assertFalse(node.available)
            finally:
                voice_release.set()
                sync_release.set()
                if removing is not None:
                    await asyncio.wait_for(removing, 2.0)

            self.assertNotIn("MAIN", self.manager.pool.label_to_node)

    async def test_removal_quiesces_node_before_player_teardown(self) -> None:
        voice_started = asyncio.Event()
        voice_release = asyncio.Event()

        async def change_voice_state(**_kwargs: object) -> None:
            voice_started.set()
            await voice_release.wait()

        port = await self._start_server(close_first=False)
        async with self._lavalink_config(port):
            await self.manager.initialize()
            node = self.manager.pool.label_to_node["MAIN"]
            player = self._attach_player(node)
            player.guild.change_voice_state = AsyncMock(side_effect=change_voice_state)
            await self.handlers.cleanup()

            removing = asyncio.create_task(self.manager._remove_or_close_node(node))
            try:
                await asyncio.wait_for(voice_started.wait(), 1.0)
                self.assertFalse(self.manager.has_ready_node())
                self.assertFalse(node.available)
            finally:
                voice_release.set()

            await asyncio.wait_for(removing, 2.0)
            self.assertNotIn("MAIN", self.manager.pool.label_to_node)

    async def test_removed_node_with_hung_http_closes_without_waiting(self) -> None:
        delete_started = asyncio.Event()
        delete_release = asyncio.Event()

        async def delete_player(_request: web.Request) -> web.Response:
            delete_started.set()
            await delete_release.wait()
            return web.Response(status=204)

        port = await self._start_server(close_first=False, delete_player=delete_player)
        async with self._lavalink_config(port):
            await self.manager.initialize()
            node = self.manager.pool.label_to_node["MAIN"]
            await self.handlers.cleanup()
            await self.manager.pool.remove_node(node, transfer_players=False)
            await node.connect(player_cls=MusicPlayer)
            player = self._attach_player(node)
            player.guild.change_voice_state = AsyncMock()

            try:
                with patch.object(config, "LAVALINK_CLEANUP_TIMEOUT", 0.5):
                    await asyncio.wait_for(
                        self.manager._remove_or_close_node(node), 3.0
                    )
            finally:
                delete_release.set()

            self.assertTrue(delete_started.is_set())
            self.assertFalse(node.available)

    async def test_registered_node_reconnects_without_bot_replacement(self) -> None:
        port = await self._start_server(close_first=False)
        async with self._lavalink_config(port):
            await self.manager.initialize()
            node = self.manager.pool.label_to_node["MAIN"]
            first_ws = self.connections[0]
            self.delay_ready = True
            self.second_connected.clear()
            await first_ws.close()
            try:
                await asyncio.wait_for(self.second_connected.wait(), 2)
                self.assertFalse(await self.manager.ensure_available())
                self.assertIs(self.manager.pool.label_to_node["MAIN"], node)
                self.assertFalse(node.available)
            finally:
                self.ready_release.set()
            await self._wait_until(lambda: node.available)
            self.assertIs(self.manager.pool.label_to_node["MAIN"], node)
            self.assertEqual(self.websocket_attempts, 2)
            self.assertTrue(node.resumed)

    async def test_cancelled_availability_waiter_keeps_initialization(
        self,
    ) -> None:
        self.delay_ready = True
        port = await self._start_server()
        async with self._lavalink_config(port):
            initializing = asyncio.create_task(self.manager.initialize())
            await asyncio.wait_for(self.second_connected.wait(), 2.0)
            waiter = asyncio.create_task(self.manager.ensure_available())
            await asyncio.sleep(0)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertFalse(initializing.done())

            self.ready_release.set()
            await asyncio.wait_for(initializing, 2.0)

        self.assertFalse(self.manager._init_lock.locked())
        self.assertTrue(self.manager.has_ready_node())


class TestLavalinkBootstrap(unittest.IsolatedAsyncioTestCase):
    async def test_queued_connection_attempt_observes_new_retry_cooldown(self) -> None:
        entered, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def fail_connect(**_kwargs: object) -> None:
            entered.set()
            await release.wait()
            raise aiohttp.ClientConnectionError("offline")

        async def queued_attempt() -> bool:
            queued.set()
            return await self.manager.ensure_available()

        self.pool.create_node = AsyncMock(side_effect=fail_connect)
        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(self.manager.ensure_available())
            try:
                await asyncio.wait_for(entered.wait(), 1.0)
                second = tasks.create_task(queued_attempt())
                await asyncio.wait_for(queued.wait(), 1.0)
            finally:
                release.set()

        self.assertFalse(first.result())
        self.assertFalse(second.result())
        self.pool.create_node.assert_awaited_once()

        self.manager._next_connect_retry_at = 0.0
        self.assertFalse(await self.manager.ensure_available())
        self.assertEqual(self.pool.create_node.await_count, 2)

    async def test_connect_deadline_releases_waiters_and_shutdown(self) -> None:
        entered, queued, closing_entered = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        cancelled = asyncio.Event()
        deadline = asyncio.timeout(None)

        async def create_node(**_kwargs: object) -> None:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def queued_attempt() -> bool:
            queued.set()
            return await self.manager.ensure_available()

        async def close() -> None:
            closing_entered.set()
            await self.manager.cleanup()

        self.pool.create_node = AsyncMock(side_effect=create_node)
        with patch.object(asyncio, "timeout", return_value=deadline):
            async with asyncio.TaskGroup() as tasks:
                first = tasks.create_task(self.manager.ensure_available())
                await asyncio.wait_for(entered.wait(), 1.0)
                second = tasks.create_task(queued_attempt())
                await asyncio.wait_for(queued.wait(), 1.0)
                closing = tasks.create_task(close())
                await asyncio.wait_for(closing_entered.wait(), 1.0)
                self.assertFalse(closing.done())
                self.pool.close.assert_not_awaited()
                deadline.reschedule(asyncio.get_running_loop().time())
                self.assertFalse(await asyncio.wait_for(first, 1.0))
                self.assertFalse(await asyncio.wait_for(second, 1.0))
                await asyncio.wait_for(closing, 1.0)

        self.assertTrue(cancelled.is_set())
        self.pool.create_node.assert_awaited_once()
        self.pool.close.assert_awaited_once()

    async def _make_test_node(
        self,
        websocket: Callable[[web.Request], Awaitable[web.StreamResponse]],
        *,
        own_session: bool = True,
    ) -> mafic.Node[discord.Client]:
        """Build a node against a local test server.

        Production leaves the HTTP session to Mafic, so ``own_session`` is the
        default. The caller-supplied variant documents that Mafic never closes
        a session it does not own. ``self._sessions`` exposes whichever session
        the node used so a test can assert who closed it.
        """

        async def version(_request: web.Request) -> web.Response:
            return web.Response(text="4.2.2")

        app = web.Application()
        app.router.add_get("/version", version)
        app.router.add_get("/v4/websocket", websocket)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        port = server.make_url("/").port
        if port is None:
            self.fail("Test server has no port")

        client = MagicMock(spec=discord.Client)
        client.user = MagicMock(id=123)
        client.wait_until_ready = AsyncMock()
        self._sessions: list[aiohttp.ClientSession] = []
        if own_session:
            original_create_session = cast(_CreateSession, mafic.Node._create_session)

            async def create_session(
                candidate: mafic.Node[discord.Client],
            ) -> aiohttp.ClientSession:
                session = await original_create_session(candidate)
                self._sessions.append(session)
                return session

            patcher = patch.object(mafic.Node, "_create_session", create_session)
            patcher.start()
            self.addCleanup(patcher.stop)
            node = mafic.Node[discord.Client](
                host=server.host,
                port=port,
                label="deadline-test",
                password=self.id(),
                client=client,
            )
        else:
            session = aiohttp.ClientSession()
            self.addAsyncCleanup(session.close)
            self._sessions.append(session)
            node = mafic.Node[discord.Client](
                host=server.host,
                port=port,
                label="deadline-test",
                password=self.id(),
                client=client,
                session=session,
            )
        self.addAsyncCleanup(node.close)
        self.manager.bot = client
        real_pool: mafic.NodePool[discord.Client] = mafic.NodePool(client)
        self.manager.pool = real_pool
        self.enterContext(patch("mafic.pool.Node", return_value=node))
        return node

    async def test_http_ready_but_websocket_unavailable_obeys_deadline(self) -> None:
        handshake_attempted = asyncio.Event()

        async def websocket(_request: web.Request) -> web.Response:
            handshake_attempted.set()
            raise web.HTTPServiceUnavailable

        node = await self._make_test_node(websocket)
        with patch.object(config, "LAVALINK_CONNECT_TIMEOUT", 1.0):
            self.assertFalse(
                await asyncio.wait_for(self.manager.ensure_available(), 3.0)
            )
            self.assertTrue(handshake_attempted.is_set())
            self.assertFalse(node.available)
            self.assertEqual(len(self._sessions), 1)
            self.assertTrue(self._sessions[0].closed)
            self.assertTrue(self.manager.is_known_unavailable())
            self.assertFalse(await self.manager.ensure_available())
            await asyncio.wait_for(self.manager.cleanup(), 1.0)

    async def test_unready_websocket_is_closed_after_deadline(self) -> None:
        connected, disconnected = asyncio.Event(), asyncio.Event()

        async def websocket(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            connected.set()
            async for _message in ws:
                pass
            disconnected.set()
            return ws

        node = await self._make_test_node(websocket)
        with patch.object(config, "LAVALINK_CONNECT_TIMEOUT", 1.0):
            self.assertFalse(
                await asyncio.wait_for(self.manager.ensure_available(), 3.0)
            )

        self.assertTrue(connected.is_set())
        await asyncio.wait_for(disconnected.wait(), 1.0)
        self.assertEqual(len(self._sessions), 1)
        self.assertTrue(self._sessions[0].closed)
        self.assertFalse(node.available)

    async def test_caller_supplied_session_is_left_open(self) -> None:
        """Neither side closes a session Mafic does not own."""

        async def websocket(_request: web.Request) -> web.Response:
            raise web.HTTPServiceUnavailable

        await self._make_test_node(websocket, own_session=False)
        with patch.object(config, "LAVALINK_CONNECT_TIMEOUT", 1.0):
            self.assertFalse(
                await asyncio.wait_for(self.manager.ensure_available(), 3.0)
            )

        self.assertEqual(len(self._sessions), 1)
        self.assertFalse(self._sessions[0].closed)
        await asyncio.wait_for(self.manager.cleanup(), 1.0)

    async def test_cleanup_waits_for_active_node_initialization(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        closing_entered = asyncio.Event()

        async def create_node(**_kwargs: object) -> None:
            entered.set()
            await release.wait()

        async def close() -> None:
            closing_entered.set()
            await self.manager.cleanup()

        self.pool.create_node = AsyncMock(side_effect=create_node)
        initializing = asyncio.create_task(self.manager.initialize())
        await asyncio.wait_for(entered.wait(), 2)
        closing = asyncio.create_task(close())
        await asyncio.wait_for(closing_entered.wait(), 2)
        self.pool.close.assert_not_awaited()
        self.assertFalse(closing.done())
        release.set()
        await asyncio.wait_for(initializing, 2)
        await asyncio.wait_for(closing, 2)
        self.pool.close.assert_awaited_once()

    @override
    def setUp(self) -> None:
        self.pool = MagicMock()
        self.pool.nodes = []
        self.pool.label_to_node = {}
        self.pool.managed_nodes = ()
        self.pool.failed_nodes = ()
        self.pool.create_node = AsyncMock()
        self.pool.close = AsyncMock()
        self.pool.remove_node = AsyncMock()
        with patch.object(mafic, "NodePool", return_value=self.pool):
            self.manager = ConnectionManager(MagicMock())

    @override
    async def asyncTearDown(self) -> None:
        await self.manager.cleanup()

    async def test_ensure_available_returns_false_for_terminal_http_errors(
        self,
    ) -> None:
        for error in (
            mafic.HTTPUnauthorized("invalid credentials"),
            mafic.HTTPException(403, "forbidden"),
        ):
            with self.subTest(error=type(error).__name__):
                self.pool.create_node = AsyncMock(side_effect=error)

                self.assertFalse(await self.manager.ensure_available())
                self.assertTrue(self.manager.is_known_unavailable())
                self.assertEqual(self.manager._last_connect_error, type(error).__name__)
                self.assertEqual(self.manager._next_connect_retry_at, 0.0)
                self.assertFalse(await self.manager.ensure_available())

                self.assertEqual(self.pool.create_node.await_count, 2)

    async def test_join_unlocked_returns_unavailable_for_terminal_http_errors(
        self,
    ) -> None:
        for error in (
            mafic.HTTPUnauthorized("invalid credentials"),
            mafic.HTTPException(403, "forbidden"),
        ):
            with self.subTest(error=type(error).__name__):
                guild = MagicMock(spec=discord.Guild, voice_client=None)
                channel = MagicMock(spec=discord.VoiceChannel)
                channel.connect = AsyncMock()
                self.pool.create_node = AsyncMock(side_effect=error)

                result = await self.manager._join_unlocked(guild, channel)

                self.assertEqual(
                    result, (VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None)
                )
                self.pool.create_node.assert_awaited_once()
                channel.connect.assert_not_awaited()

    async def test_ensure_available_propagates_programming_errors(self) -> None:
        for error in (RuntimeError("bug"), TypeError("bug"), AssertionError("bug")):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(self.manager, "initialize", side_effect=error),
                self.assertRaises(type(error)) as raised,
            ):
                await self.manager.ensure_available()

            self.assertIs(raised.exception, error)

    async def test_transient_connect_errors_become_retryable_node_unavailability(
        self,
    ) -> None:
        request_info = MagicMock(
            spec=aiohttp.RequestInfo, real_url="https://localhost:2333/v4/websocket"
        )
        errors = (
            mafic.HTTPException(503, "unavailable"),
            mafic.HTTPException(429, "rate limited"),
            aiohttp.WSServerHandshakeError(request_info, (), status=503),
            aiohttp.WSServerHandshakeError(request_info, (), status=429),
            aiohttp.ClientResponseError(request_info, (), status=503),
            aiohttp.ClientConnectionError("offline"),
            aiohttp.ClientPayloadError("incomplete response"),
            TimeoutError(),
        )
        for error in errors:
            with self.subTest(error=repr(error)):
                self.pool.create_node = AsyncMock(side_effect=error)
                self.manager._next_connect_retry_at = 0.0

                with (
                    patch.object(time, "monotonic", return_value=100.0),
                    self.assertRaises(NodeNotConnectedError) as raised,
                ):
                    await self.manager.initialize()

                self.assertIs(raised.exception.__cause__, error)
                self.assertEqual(
                    self.manager._next_connect_retry_at,
                    100.0 + config.LAVALINK_CONNECT_RETRY_DELAY,
                )
                self.pool.create_node.assert_awaited_once()

    async def test_terminal_connect_errors_stop_bootstrap_without_retry(self) -> None:
        request_info = MagicMock(
            spec=aiohttp.RequestInfo, real_url="https://localhost:2333/v4/websocket"
        )
        connection_key = MagicMock(host="localhost", port=2333, is_ssl=True, ssl=True)
        errors = (
            mafic.HTTPUnauthorized("invalid credentials"),
            mafic.HTTPBadRequest("bad request"),
            mafic.HTTPNotFound("missing endpoint"),
            mafic.HTTPException(403, "forbidden"),
            aiohttp.WSServerHandshakeError(request_info, (), status=401),
            aiohttp.WSServerHandshakeError(request_info, (), status=403),
            aiohttp.ClientResponseError(request_info, (), status=400),
            aiohttp.InvalidURL("invalid URL"),
            aiohttp.RedirectClientError("invalid redirect"),
            aiohttp.TooManyRedirects(
                request_info, (MagicMock(spec=aiohttp.ClientResponse),), status=302
            ),
            aiohttp.ClientError("unclassified client error"),
            aiohttp.ClientConnectorCertificateError(
                connection_key, ssl.SSLCertVerificationError(1, "untrusted certificate")
            ),
            aiohttp.ClientConnectorSSLError(
                connection_key, ssl.SSLError(1, "unsupported TLS protocol")
            ),
            aiohttp.ServerFingerprintMismatch(
                b"expected", b"actual", "localhost", 2333
            ),
        )
        for error in errors:
            with self.subTest(error=repr(error)):
                self.pool.create_node = AsyncMock(side_effect=error)
                sleep = AsyncMock()

                with (
                    patch.object(asyncio, "sleep", sleep),
                    self.assertLogs(
                        connection_module.logger, level="WARNING"
                    ) as captured,
                ):
                    self.manager.start_lazy_connect()
                    task = self.manager._lazy_connect_task
                    if task is None:
                        self.fail("Bootstrap task was not scheduled")
                    await task

                self.pool.create_node.assert_awaited_once()
                sleep.assert_not_awaited()
                self.assertTrue(self.manager.is_known_unavailable())
                self.assertEqual(self.manager._last_connect_error, type(error).__name__)
                self.assertEqual(self.manager._next_connect_retry_at, 0.0)
                self.assertEqual(len(captured.records), 1)
                self.assertEqual(
                    captured.records[0].getMessage(),
                    "Lavalink unavailable due to terminal connection failure "
                    f"({type(error).__name__})",
                )
                self.assertIsNone(captured.records[0].exc_info)

    async def test_first_attempt_success_exits_without_sleep(self) -> None:
        initialize = AsyncMock(
            side_effect=lambda: setattr(self.pool, "nodes", [MagicMock(available=True)])
        )
        sleep = AsyncMock()

        with (
            patch.object(self.manager, "initialize", initialize),
            patch.object(asyncio, "sleep", sleep),
        ):
            self.manager.start_lazy_connect()
            task = self.manager._lazy_connect_task
            if task is None:
                self.fail("Bootstrap task was not scheduled")
            await task

        initialize.assert_awaited_once_with()
        sleep.assert_not_awaited()
        self.assertTrue(task.done())

    async def test_unavailable_attempt_retries_after_remaining_cooldown(self) -> None:
        await self._assert_bootstrap_retries_after_cooldown(
            aiohttp.ClientConnectionError("offline")
        )

    async def test_http_503_retries_after_remaining_cooldown(self) -> None:
        await self._assert_bootstrap_retries_after_cooldown(
            mafic.HTTPException(503, "unavailable")
        )

    async def _assert_bootstrap_retries_after_cooldown(self, error: Exception) -> None:
        node = MagicMock(label="test", available=True)
        attempts = 0

        def connect(*, player_cls: object, **_kwargs: object) -> None:
            nonlocal attempts
            self.assertIs(player_cls, MusicPlayer)
            attempts += 1
            if attempts == 1:
                raise error
            self.pool.nodes = [node]
            self.pool.label_to_node = {"test": node}

        self.pool.create_node = AsyncMock(side_effect=connect)
        with (
            patch.object(time, "monotonic", return_value=100.0) as clock,
            patch.object(asyncio, "sleep", new=AsyncMock()) as sleep,
        ):

            def advance_clock(delay: float) -> None:
                self.assertFalse(self.manager._init_lock.locked())
                clock.return_value = 100.0 + delay

            sleep.side_effect = advance_clock
            self.manager.start_lazy_connect()
            task = self.manager._lazy_connect_task
            if task is None:
                self.fail("Bootstrap task was not scheduled")
            await task

        self.assertEqual(attempts, 2)
        sleep.assert_awaited_once_with(config.LAVALINK_CONNECT_RETRY_DELAY)
        self.assertTrue(self.manager.has_ready_node())
        self.assertEqual(self.manager._next_connect_retry_at, 0.0)

    async def test_ready_node_from_another_path_ends_sleep_without_initializing(
        self,
    ) -> None:
        sleeping = asyncio.Event()
        resume = asyncio.Event()
        self.manager._next_connect_retry_at = 105.0
        initialize = AsyncMock()

        async def wait_for_node(_delay: float) -> None:
            sleeping.set()
            await resume.wait()

        with (
            patch.object(time, "monotonic", return_value=100.0),
            patch.object(asyncio, "sleep", wait_for_node),
            patch.object(self.manager, "initialize", initialize),
        ):
            self.manager.start_lazy_connect()
            task = self.manager._lazy_connect_task
            if task is None:
                self.fail("Bootstrap task was not scheduled")
            await sleeping.wait()
            for _ in range(5):
                self.manager.start_lazy_connect()
                self.assertIs(self.manager._lazy_connect_task, task)
            self.pool.nodes = [MagicMock(available=True)]
            resume.set()
            await task

        initialize.assert_not_awaited()

    async def test_cleanup_cancels_bootstrap_while_sleeping(self) -> None:
        sleeping = asyncio.Event()
        initialize = AsyncMock()

        async def wait_forever(_delay: float) -> None:
            sleeping.set()
            await asyncio.Event().wait()

        with (
            patch.object(self.manager, "initialize", initialize),
            patch.object(asyncio, "sleep", wait_forever),
        ):
            self.manager.start_lazy_connect()
            task = self.manager._lazy_connect_task
            if task is None:
                self.fail("Bootstrap task was not scheduled")
            await sleeping.wait()
            await self.manager.cleanup()

        self.assertTrue(task.cancelled())
        self.assertIsNone(self.manager._lazy_connect_task)
        initialize.assert_awaited_once_with()
        self.pool.close.assert_awaited_once_with()

    async def test_unexpected_availability_error_is_logged_once_and_stops(self) -> None:
        for error in (RuntimeError("bug"), TypeError("bug"), AssertionError("bug")):
            with self.subTest(error=type(error).__name__):
                initialize = AsyncMock(side_effect=error)
                sleep = AsyncMock()
                with (
                    patch.object(self.manager, "initialize", initialize),
                    patch.object(asyncio, "sleep", sleep),
                    self.assertLogs(
                        connection_module.logger, level="ERROR"
                    ) as captured,
                ):
                    self.manager.start_lazy_connect()
                    task = self.manager._lazy_connect_task
                    if task is None:
                        self.fail("Bootstrap task was not scheduled")
                    await task

                initialize.assert_awaited_once_with()
                sleep.assert_not_awaited()
                self.assertEqual(len(captured.records), 1)
                self.assertEqual(
                    captured.records[0].getMessage(),
                    "Unexpected lazy Lavalink connection failure",
                )
                self.assertIsNotNone(captured.records[0].exc_info)

    async def test_programming_error_in_initialize_is_not_converted_to_unavailable(
        self,
    ) -> None:
        self.pool.create_node = AsyncMock(side_effect=RuntimeError("bug"))
        sleep = AsyncMock()

        with (
            patch.object(asyncio, "sleep", sleep),
            self.assertLogs(connection_module.logger, level="ERROR") as captured,
        ):
            self.manager.start_lazy_connect()
            task = self.manager._lazy_connect_task
            if task is None:
                self.fail("Bootstrap task was not scheduled")
            await task

        self.pool.create_node.assert_awaited_once()
        sleep.assert_not_awaited()
        self.assertEqual(len(captured.records), 1)
        self.assertIsNone(self.manager._last_connect_error)

    async def test_cleanup_during_initialization_cancels_node_creation(self) -> None:
        connecting = asyncio.Event()

        async def wait_forever(*, player_cls: object, **_kwargs: object) -> None:
            self.assertIs(player_cls, MusicPlayer)
            connecting.set()
            await asyncio.Event().wait()

        self.pool.create_node = AsyncMock(side_effect=wait_forever)
        self.manager.start_lazy_connect()
        task = self.manager._lazy_connect_task
        if task is None:
            self.fail("Bootstrap task was not scheduled")
        await asyncio.wait_for(connecting.wait(), 2)
        await self.manager.cleanup()

        self.assertTrue(task.cancelled())
        self.assertIsNone(self.manager._lazy_connect_task)
        self.pool.create_node.assert_awaited_once()
        self.pool.close.assert_awaited_once_with()
