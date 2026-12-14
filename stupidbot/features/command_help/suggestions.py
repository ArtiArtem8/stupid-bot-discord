"""Pure prefix-command suggestion selection."""

from collections.abc import Iterable
from dataclasses import dataclass

from discord import app_commands
from discord.ext import commands
from rapidfuzz import fuzz, process
from rapidfuzz.utils import default_process

type Command = (
    app_commands.ContextMenu
    | app_commands.Command[app_commands.Group | commands.Cog, ..., object]
    | app_commands.Group
)


@dataclass(frozen=True)
class Suggestion:
    key: str
    root_name: str
    is_guild: bool
    score: float


@dataclass(frozen=True)
class SuggestionPair:
    primary: Suggestion | None = None
    alternative: Suggestion | None = None


def is_guild_command(command: Command) -> bool:
    """Return whether a command is only available in guild contexts."""
    if command.guild_only:
        return True
    contexts = command.allowed_contexts
    return bool(
        contexts
        and contexts.guild
        and not (contexts.dm_channel or contexts.private_channel)
    )


def cutoff_for_query(raw_query: str) -> int:
    """Choose the minimum fuzzy-match score for a raw prefix query."""
    query = default_process(raw_query)
    if len(query) <= 1:
        return 10_000
    if " " not in query and len(query) >= 8:
        return 75
    return 70


def flatten_commands(commands_: Iterable[Command]) -> dict[str, tuple[str, bool]]:
    """Flatten root commands and subcommands into fuzzy-match entries."""
    entries: dict[str, tuple[str, bool]] = {}
    for command in commands_:
        guild_only = is_guild_command(command)
        entries[command.name] = (command.name, guild_only)
        if isinstance(command, app_commands.Group):
            for subcommand in command.commands:
                entries[f"{command.name} {subcommand.name}"] = (
                    command.name,
                    guild_only,
                )
    return entries


def _rank_guild_match(item: Suggestion) -> tuple[bool, float, int]:
    return item.is_guild, item.score, len(item.key)


def _select_suggestions(
    kept: list[Suggestion],
    *,
    in_guild: bool,
) -> SuggestionPair:
    if not kept:
        return SuggestionPair()
    primary = kept[0]
    if in_guild:
        near = [item for item in kept if primary.score - item.score <= 3.0]
        if len(near) >= 2:
            near.sort(key=_rank_guild_match, reverse=True)
            return SuggestionPair(near[0], near[1])
    if len(kept) >= 2 and primary.score - kept[1].score <= 8.0:
        return SuggestionPair(primary, kept[1])
    return SuggestionPair(primary)


def find_prefix_suggestions(
    raw_query: str, commands_: Iterable[Command], *, in_guild: bool
) -> SuggestionPair:
    """Select the primary and optional alternative slash-command suggestion."""
    entries = flatten_commands(commands_)
    if not entries:
        return SuggestionPair()

    matches = process.extract(
        raw_query,
        list(entries),
        scorer=fuzz.WRatio,
        processor=default_process,
        limit=5,
    )
    cutoff = cutoff_for_query(raw_query)
    kept: list[Suggestion] = []
    for key, score, _index in matches:
        if score >= cutoff:
            root_name, guild_only = entries[key]
            kept.append(Suggestion(key, root_name, guild_only, float(score)))
    return _select_suggestions(kept, in_guild=in_guild)
