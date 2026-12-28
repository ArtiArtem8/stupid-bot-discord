"""Prefix messages do not dispatch prefix commands; guidance listeners still answer."""

import unittest
from typing import override
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands

from stupidbot.app.bot import StupidBot
from stupidbot.features.command_help.command_help_cog import PrefixBlockerCog
from tests.storage.fixtures import temporary_database


class TestPrefixDispatch(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self) -> None:
        path, _ = await temporary_database(self)
        self.bot = StupidBot(database_path=path)
        self.addAsyncCleanup(self.bot.close)

    async def test_prefixed_message_does_not_invoke_prefix_command(self) -> None:
        invoked = False

        @commands.command(name="hello")
        async def hello(_ctx: commands.Context[StupidBot]) -> None:
            nonlocal invoked
            invoked = True

        self.bot.add_command(hello)
        message = MagicMock(spec=discord.Message, content="s!hello")
        message.author = MagicMock(spec=discord.Member, id=10, bot=False)
        await self.bot.on_message(message)
        self.assertFalse(invoked)

    async def test_prefix_guidance_listener_still_answers(self) -> None:
        message = MagicMock(spec=discord.Message, content="s!hello")
        message.author = MagicMock(spec=discord.Member, id=10, bot=False)
        message.guild = None
        message.reply = AsyncMock()
        cog = PrefixBlockerCog(self.bot, self.bot.block_manager)
        await cog.on_message(message)
        message.reply.assert_awaited_once()
