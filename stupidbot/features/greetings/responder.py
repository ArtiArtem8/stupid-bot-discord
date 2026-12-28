"""Greeting matching and response policy."""

import logging
import re
import secrets
from collections.abc import Iterable, Sequence

from discord import Message
from discord.ext import commands
from rapidfuzz import fuzz
from rapidfuzz.utils import default_process

from stupidbot import settings as config
from stupidbot.features.access.operations import BlockManager
from stupidbot.i18n.catalog import catalog
from stupidbot.i18n.discord import message_context

from .phrases import EVENING_ANSWERS, EVENING_QUEST, MORNING_ANSWERS, MORNING_QUEST

logger = logging.getLogger(__name__)

_SENTENCE_SPLIT = re.compile(r"([.!?;:\n]+)")
_CLAUSE_SPLIT = re.compile(r",+")
_DISCORD_NOISE = re.compile(r"<a?:[A-Za-z0-9_]+:\d+>|<@[!&]?\d+>|<#\d+>")
_CLAUSE_BLOCKERS = frozenset(
    {
        "не",
        "нет",
        "ни",
        "что",
        "чего",
        "зачем",
        "почему",
        "кто",
        "как",
        "где",
        "когда",
        "или",
        "разве",
        "неужели",
        "значит",
        "ли",
    }
)
_MAX_EXTRA_WORDS = 3


def _normalized_tokens(text: str) -> tuple[str, ...]:
    return tuple(default_process(text).split())


def _sentence_parts(content: str) -> list[tuple[str, str]]:
    cleaned = _DISCORD_NOISE.sub(" ", content)
    parts = _SENTENCE_SPLIT.split(cleaned)
    sentences: list[tuple[str, str]] = []
    for index in range(0, len(parts), 2):
        delimiter = parts[index + 1] if index + 1 < len(parts) else ""
        sentences.append((parts[index], delimiter))
    return sentences


def _prepare_clauses(content: str) -> tuple[list[tuple[str, ...]], int]:
    active: list[tuple[str, ...]] = []
    total_tokens = 0
    for sentence, delimiter in _sentence_parts(content):
        total_tokens += len(_normalized_tokens(sentence))
        if "?" in delimiter:
            continue
        for clause in _CLAUSE_SPLIT.split(sentence):
            tokens = _normalized_tokens(clause)
            if tokens and _CLAUSE_BLOCKERS.isdisjoint(tokens):
                active.append(tokens)
    return active, total_tokens


def _best_clause_score(
    clauses: list[tuple[str, ...]],
    phrase_text: str,
    phrase_size: int,
) -> float | None:
    best: float | None = None
    for tokens in clauses:
        for start in range(len(tokens) - phrase_size + 1):
            score = float(
                fuzz.token_sort_ratio(
                    " ".join(tokens[start : start + phrase_size]), phrase_text
                )
            )
            if best is None or score > best:
                best = score
    return best


def _best_greeting_score(
    active_clauses: list[tuple[str, ...]],
    total_tokens: int,
    phrase: str,
) -> float | None:
    phrase_tokens = _normalized_tokens(phrase)
    if not phrase_tokens:
        return None
    phrase_size = len(phrase_tokens)
    if total_tokens < phrase_size:
        return None
    if total_tokens - phrase_size > _MAX_EXTRA_WORDS:
        return None
    return _best_clause_score(active_clauses, " ".join(phrase_tokens), phrase_size)


class Greetings:
    """Match greeting phrases after prefix and access checks."""

    def __init__(self, bot: commands.Bot, block_manager: BlockManager) -> None:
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
        """Return a random answer when a message fuzzy-matches a known phrase.

        A message matches when a contiguous span of whole words equal in length
        to the phrase scores at least ``threshold`` with RapidFuzz's token-sort
        ratio, the message has at most three words outside that span, and the
        matching comma clause contains no question, negation, or interrogative
        words. Interrogative sentences are skipped and Discord mentions and
        custom emoji are ignored.

        Args:
            message: Message whose content is compared.
            quests: Non-empty candidate phrases.
            answers: Non-empty answer choices.
            threshold: Minimum fuzzy-match score.

        Returns:
            A random answer when a candidate meets the threshold, otherwise
            ``None``.
        """
        active_clauses, total_tokens = _prepare_clauses(message.content)
        best_score: float | None = None
        for quest in quests:
            score = _best_greeting_score(active_clauses, total_tokens, quest)
            if score is not None and (best_score is None or score > best_score):
                best_score = score
        if best_score is None or best_score < threshold:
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
