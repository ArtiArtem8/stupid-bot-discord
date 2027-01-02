from __future__ import annotations

import secrets
import unittest
from typing import override
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from stupidbot.app import message_logging
from stupidbot.app.message_events_cog import MessageEventsCog
from stupidbot.features.greetings.phrases import (
    EVENING_ANSWERS,
    EVENING_QUEST,
    MORNING_ANSWERS,
    MORNING_QUEST,
)


class TestGreetingPrefix(unittest.IsolatedAsyncioTestCase):
    async def test_public_greeting_uses_guild_locale_and_preserves_media_links(
        self,
    ) -> None:
        bot = MagicMock()
        bot.get_guild.return_value.preferred_locale = discord.Locale.korean
        cog = MessageEventsCog(bot, MagicMock())
        for answer, expected in (
            (
                MORNING_ANSWERS[3],
                "좋은 아침이에요! 기분 좋고 활기찬 하루 보내시고, "
                "계획한 일도 모두 잘 풀리길 바라요.",
            ),
            (MORNING_ANSWERS[0], MORNING_ANSWERS[0]),
        ):
            with (
                self.subTest(answer=answer),
                patch.object(secrets, "choice", return_value=answer),
            ):
                message = MagicMock(content="доброе утро")
                message.channel.send = AsyncMock()
                await cog.greetings.quest_process_message(message)
                message.channel.send.assert_awaited_once_with(expected)

    async def test_string_and_sequence_ignore_only_complete_prefixes(self) -> None:
        for prefixes in ("s!", ["s!", "bot!"]):
            for content, accepted in (("!Доброе утро", True), ("s!hello", False)):
                with self.subTest(prefixes=prefixes, content=content):
                    bot = MagicMock(get_prefix=AsyncMock(return_value=prefixes))
                    cog = MessageEventsCog(bot, MagicMock())
                    message = MagicMock(content=content, guild=None)
                    message.author.bot = False
                    with (
                        patch.object(message_logging, "log_message"),
                        patch.object(
                            cog.greetings,
                            "quest_process_message",
                            new_callable=AsyncMock,
                        ) as process,
                    ):
                        await cog.on_message(message)
                    self.assertEqual(process.await_count, int(accepted))

    async def test_evening_phrase_sends_evening_answer(self) -> None:
        bot = MagicMock()
        bot.get_guild.return_value.preferred_locale = discord.Locale.russian
        cog = MessageEventsCog(bot, MagicMock())
        message = MagicMock(content="поспать бы")
        message.channel.send = AsyncMock()
        with patch.object(secrets, "choice", return_value=EVENING_ANSWERS[0]):
            await cog.greetings.quest_process_message(message)
        message.channel.send.assert_awaited_once_with(EVENING_ANSWERS[0])

    async def test_short_message_guard_skips_greeting(self) -> None:
        cog = MessageEventsCog(MagicMock(), MagicMock())
        message = MagicMock(content="утро")
        message.channel.send = AsyncMock()
        await cog.greetings.quest_process_message(message)
        message.channel.send.assert_not_awaited()


class TestGreetingMatching(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.greetings = MessageEventsCog(MagicMock(), MagicMock()).greetings

    def test_trigger_table_matches_product_boundary(self) -> None:
        cases = (
            ("доброе утро", "morning"),
            ("доброго утра", "morning"),
            ("добрым утром", "morning"),
            ("с добрым утром", "morning"),
            ("Всем доброе утро!", "morning"),
            ("добре утро", "morning"),
            ("доброе утро, друзья!", "morning"),
            ("доброе утро всем", "morning"),
            ("утро доброе", "morning"),
            ("доброе утречко", "morning"),
            ("доброе утро <:wave:123> <:coffee:456>", "morning"),
            ("доброе утро <a:wave:123>", "morning"),
            ("доброе утро <@123456>", "morning"),
            ("доброе утро <@&123456>", "morning"),
            ("доброе утро <#987654>", "morning"),
            ("доброе утро, как дела", "morning"),
            ("доброе утро! кстати, что случилось?", "morning"),
            ("доброе утро! как дела?", "morning"),
            ("**доброе утро**, чат!", "morning"),
            ("утро доброе, кто живой?", "morning"),
            ("спокойной ночи", "evening"),
            ("доброй ночи всем", "evening"),
            ("до завтра", "evening"),
            ("ну всё, до завтра!", "evening"),
            ("до завтра зрители", "evening"),
            ("до завтра, Анна", "evening"),
            ("до завтра, я спать", "evening"),
            ("до завтра, хорошей игры", "evening"),
            ("я уже отрубаюсь", "evening"),
            ("пора спать", "evening"),
            ("отрубаюсь", "evening"),
            ("хочу спать", "evening"),
            ("поспать бы", "evening"),
            ("не могу уснуть, доброй ночи", "evening"),
            ("персонаж", None),
            ("добро", None),
            ("доброе", None),
            ("вечером", None),
            ("дозавтра", None),
            ("завтра до", None),
            ("завтра до обеда", None),
            ("продлили до завтра", None),
            ("до завтра усилители", None),
            ("до завтра, Анна занята", None),
            ("до завтра! это срок", None),
            ("я отрубаюсь от сервера", None),
            ("отрубаюська", None),
            ("ему пора спать", None),
            ("она написала, доброе утро", None),
            ("спокойной ночи сборник", None),
            ("доброе утро началось", None),
            ("доброе, утро", None),
            ("> доброе утро", None),
            ("`до завтра`", None),
            ("«доброй ночи»", None),
            ("завтра на работу", None),
            ("увидимся завтра", None),
            ("мне сон приснился", None),
            (
                "мне сегодня сон приснился про драконов и длинный путь домой",
                None,
            ),
            (
                "Ребята, доброе утро! Сегодня отличный день, желаю всем хорошего "
                "настроения и продуктивной работы",
                None,
            ),
            ("доброе утро?", None),
            ("доброе утро, или нет?", None),
            ("пора спать, или ещё посидим?", None),
            ("пора спать, да?", None),
            ("доброе утро, правда?", None),
            ("доброе утро или нет?", None),
            ("это не доброе утро", None),
            ("я не спать пришёл", None),
            ("буду спать", None),
            ("доброе утро как дела", None),
            ("не могу уснуть доброй ночи", None),
            ("доброе утро, я очень рад тебя видеть", None),
        )
        for content, expected in cases:
            with self.subTest(content=content):
                message = MagicMock(content=content)
                morning = self.greetings.process_fuzzy_message(
                    message, MORNING_QUEST, MORNING_ANSWERS
                )
                evening = self.greetings.process_fuzzy_message(
                    message, EVENING_QUEST, EVENING_ANSWERS
                )
                if expected == "morning":
                    self.assertIsNotNone(morning)
                    self.assertIn(morning, MORNING_ANSWERS)
                    self.assertIsNone(evening)
                elif expected == "evening":
                    self.assertIsNone(morning)
                    self.assertIsNotNone(evening)
                    self.assertIn(evening, EVENING_ANSWERS)
                else:
                    self.assertIsNone(morning)
                    self.assertIsNone(evening)

    def test_threshold_parameter_is_respected(self) -> None:
        message = MagicMock(content="добре утро")
        self.assertIsNone(
            self.greetings.process_fuzzy_message(
                message, MORNING_QUEST, MORNING_ANSWERS, threshold=100
            )
        )
        answer = self.greetings.process_fuzzy_message(
            message, MORNING_QUEST, MORNING_ANSWERS, threshold=95
        )
        self.assertIn(answer, MORNING_ANSWERS)
