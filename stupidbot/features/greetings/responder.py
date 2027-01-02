"""Greeting matching and response policy."""

import logging
import secrets
from collections.abc import Iterable, Sequence

from discord import Message
from discord.ext import commands

from stupidbot import settings as config
from stupidbot.discord_ui.access import BlockedUsers
from stupidbot.i18n.catalog import catalog
from stupidbot.i18n.discord import message_context

from .matching import match_score
from .phrases import EVENING_ANSWERS, EVENING_QUEST, MORNING_ANSWERS, MORNING_QUEST

logger = logging.getLogger(__name__)


class Greetings:
    """Match greeting phrases after prefix and access checks."""

    def __init__(self, bot: commands.Bot, block_manager: BlockedUsers) -> None:
        self.bot = bot
        self.block_manager = block_manager

    async def handle_message(self, message: Message) -> None:
        if message.author.bot:
            return
        prefix = await self.bot.get_prefix(message)
        prefixes = (prefix,) if isinstance(prefix, str) else tuple(prefix)
        if message.content.startswith(prefixes):
            return
        if message.guild and await self.block_manager.is_user_blocked(
            message.guild.id, message.author.id
        ):
            return
        try:
            await self.quest_process_message(message)
        except Exception:
            logger.exception("Failed to process message %s", message.id)

    async def quest_process_message(self, message: Message) -> None:
        if len(message.content) < 5:
            return
        res = self.process_fuzzy_message(message, MORNING_QUEST, MORNING_ANSWERS)
        if res:
            await self._send_answer(message, res)
            return
        res = self.process_fuzzy_message(message, EVENING_QUEST, EVENING_ANSWERS)
        if res:
            await self._send_answer(message, res)

    async def _send_answer(self, message: Message, answer: str) -> None:
        context = await message_context(self.bot, message)
        text = (
            answer
            if answer.startswith("https://")
            else catalog("greetings", context.language).pgettext("answer", answer)
        )
        await message.channel.send(text)

    def process_fuzzy_message(
        self,
        message: Message,
        quests: Iterable[str],
        answers: Sequence[str],
        threshold: int = config.FUZZY_THRESHOLD_DEFAULT,
    ) -> str | None:
        """Choose a reply only for a direct greeting or sign-off.

        The threshold applies to spelling variation within the greeting.
        Surrounding words must independently fit a short chat message.
        """
        best_score = match_score(message.content, quests, threshold)
        if not best_score:
            return None
        if config.MESSAGE_LOG_ENABLED:
            logger.info(
                "Fuzzy response matched: %s",
                {
                    "message_id": message.id,
                    "guild_id": message.guild.id if message.guild else None,
                    "channel_id": message.channel.id,
                    "content": message.content,
                    "score": best_score,
                },
            )
        return secrets.choice(answers) if answers else None
