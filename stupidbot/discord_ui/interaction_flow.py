"""Interaction acknowledgement helpers."""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import aiohttp
import discord
from discord import Interaction

from stupidbot.discord_ui.exceptions import InteractionAcknowledgementError

logger = logging.getLogger(__name__)

_FOLLOWUP_ONLY = "stupidbot.response.followup_only"
_DEFERRED_PRIVATE = "stupidbot.response.deferred_private"
TRANSPORT_ERRORS = (aiohttp.ClientError, TimeoutError)


def has_deferred_original(interaction: Interaction) -> bool:
    """Whether the command can still edit its deferred original."""
    return (
        interaction.response.type
        is discord.InteractionResponseType.deferred_channel_message
        and interaction.extras.get(_FOLLOWUP_ONLY) is not True
    )


@asynccontextmanager
async def deferred_placeholder(
    interaction: Interaction, content: str
) -> AsyncGenerator[None]:
    """Complete a public defer before sending a private or silent follow-up.

    Discord treats the first follow-up to a loading response as an edit and
    ignores its visibility flags. Later feedback must use a new message even
    when sending the intended follow-up fails.
    """
    await interaction.edit_original_response(
        content=content, embed=None, attachments=[], view=None
    )
    interaction.extras[_FOLLOWUP_ONLY] = True
    try:
        yield
    finally:
        try:
            await interaction.delete_original_response()
        except (discord.HTTPException, *TRANSPORT_ERRORS):
            logger.debug("Could not remove response placeholder", exc_info=True)


async def defer_command(interaction: Interaction, *, ephemeral: bool) -> None:
    """Acknowledge before command work, preserving the initial response audience.

    Failed acknowledgements abort the caller before it can perform side effects.
    A prior response is left intact, including its original visibility.
    """
    await _defer(interaction, thinking=True, ephemeral=ephemeral)


async def deferred_response_is_private(interaction: Interaction) -> bool:
    """Read the acknowledgement audience, including defers made outside this module."""
    private: object = interaction.extras.get(_DEFERRED_PRIVATE)
    if isinstance(private, bool):
        return private
    message = await interaction.original_response()
    private = message.flags.ephemeral
    interaction.extras[_DEFERRED_PRIVATE] = private
    return private


async def ack_component(interaction: Interaction) -> None:
    """Acknowledge before component work without displaying a loading state."""
    await _defer(
        interaction,
        thinking=False,
        ephemeral=False,
    )


async def _defer(interaction: Interaction, *, thinking: bool, ephemeral: bool) -> None:
    if interaction.response.is_done():
        return

    try:
        await interaction.response.defer(
            thinking=thinking,
            ephemeral=ephemeral,
        )
    except discord.InteractionResponded:
        return
    except (discord.HTTPException, *TRANSPORT_ERRORS) as error:
        raise InteractionAcknowledgementError() from error
    if thinking:
        interaction.extras[_DEFERRED_PRIVATE] = ephemeral
