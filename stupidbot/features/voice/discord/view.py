"""Owner-only progressive disclosure with atomic attachment updates."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from io import BytesIO
from typing import Self, override

import discord

from stupidbot.discord_ui.access import check_component_access
from stupidbot.discord_ui.emojis import (
    RESTART_EMOJI,
    SOCIAL_EMOJI,
    STATISTIC_EMOJI,
    TRASH_EMOJI,
    XP_EMOJI,
)
from stupidbot.discord_ui.errors import handle_app_command_error
from stupidbot.discord_ui.feedback import FeedbackType, FeedbackUI
from stupidbot.features.voice.discord.attachments import (
    detail_embed,
    retained_attachments,
)
from stupidbot.features.voice.messages import VoiceMessages
from stupidbot.features.voice.profile.media import (
    MEDIA_BYTE_LIMIT,
    ProfileMedia,
    RenderBusyError,
)
from stupidbot.features.voice.profile.model import VoiceProfile
from stupidbot.features.voice.profile.presentation import CardIdentity
from stupidbot.features.voice.timeline import VoiceTimeline
from stupidbot.i18n.catalog import catalog
from stupidbot.i18n.discord import interaction_context

logger = logging.getLogger(__name__)


async def send_profile_busy(interaction: discord.Interaction) -> None:
    """Tell the requester privately that profile preparation cannot admit work."""
    context = await interaction_context(interaction, private=True)
    await FeedbackUI.send(
        interaction,
        feedback_type=FeedbackType.INFO,
        description=catalog("voice", context.language).pgettext(
            "busy", "Cards are busy right now. Please try again later."
        ),
        ephemeral=True,
    )


class ProfileDetail(StrEnum):
    """The three independently revealable cards, in user-selected order."""

    ACTIVITY = "activity"
    PEOPLE = "people"
    XP = "xp"


@dataclass(frozen=True, slots=True)
class ProfileSlice:
    """Source of the displayed lifetime and recent values until Refresh."""

    timeline: VoiceTimeline
    as_of: datetime
    profile: VoiceProfile
    identity: CardIdentity


@dataclass(frozen=True, slots=True)
class PreparedProfile:
    """Image bytes for one edit; the view keeps only its confirmed slice."""

    source: ProfileSlice
    main: ProfileMedia | None
    details: dict[ProfileDetail, ProfileMedia]


class ProfileAction(StrEnum):
    """Concrete controls for details and message actions."""

    ACTIVITY = "activity"
    PEOPLE = "people"
    XP = "xp"
    REFRESH = "refresh"
    DELETE = "delete"


_ACTION_EMOJIS = {
    ProfileAction.ACTIVITY: STATISTIC_EMOJI,
    ProfileAction.PEOPLE: SOCIAL_EMOJI,
    ProfileAction.XP: XP_EMOJI,
    ProfileAction.REFRESH: RESTART_EMOJI,
    ProfileAction.DELETE: TRASH_EMOJI,
}


class ProfileActionButton(discord.ui.Button["VoiceProfileView"]):
    def __init__(self, action: ProfileAction) -> None:
        super().__init__(
            emoji=_ACTION_EMOJIS[action],
            style=(
                discord.ButtonStyle.danger
                if action is ProfileAction.DELETE
                else discord.ButtonStyle.secondary
            ),
            custom_id=f"voice-profile:{action.value}",
        )
        self.action = action

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is not None:
            await self.view.perform(self.action, interaction)
        else:
            # An already dispatched click can outlive successful button removal.
            await interaction.response.defer()


class VoiceProfileView(discord.ui.View):
    """Serialize edits and retain the slice of the last confirmed publication.

    The action lock protects the confirmation of the message, slice and visible
    details together. A lost receipt leaves the last confirmation intact but
    disables attachment retention until a full payload succeeds.
    """

    def __init__(
        self,
        owner_id: int,
        prepare: Callable[
            [ProfileSlice | None, tuple[ProfileDetail, ...], bool],
            Awaitable[PreparedProfile],
        ],
        *,
        private: bool = True,
    ) -> None:
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.private = private
        self.revealed_order: list[ProfileDetail] = []
        self.message: discord.InteractionMessage | None = None
        self.slice: ProfileSlice | None = None
        self._prepare = prepare
        self._uncertain = False
        self._action_lock = asyncio.Lock()
        self._pending_action: ProfileAction | None = None
        self.buttons: dict[ProfileAction, ProfileActionButton] = {}
        for action in ProfileAction:
            if private and action is ProfileAction.DELETE:
                continue
            button = ProfileActionButton(action)
            self.buttons[action] = button
            self.add_item(button)

    @override
    def to_components(self) -> list[dict[str, object]]:
        # Serialize a successful edit's proposed controls without mutating the
        # live View before the network await. All five controls fit one row.
        components = [
            button.to_component_dict()
            for button in self.buttons.values()
            if button in self.children and button.action != self._pending_action
        ]
        return [{"type": 1, "components": components}] if components else []

    async def open(self, interaction: discord.Interaction) -> bool:
        """Publish the deferred command response using the Refresh edit path."""
        async with self._action_lock:
            return await self._show(interaction)

    @override
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            context = await interaction_context(interaction, private=True)
            await interaction.response.send_message(
                catalog("voice", context.language).pgettext(
                    "not_your_card", "This is not your card."
                ),
                ephemeral=True,
            )
            return False
        return True

    async def perform(
        self, action: ProfileAction, interaction: discord.Interaction
    ) -> None:
        """Authorize and acknowledge before waiting for a running card action."""
        if not await self.interaction_check(interaction):
            return
        # Owners can delete their published card even when access is blocked.
        if action is not ProfileAction.DELETE and not await check_component_access(
            interaction
        ):
            return
        if action is ProfileAction.REFRESH and self._action_lock.locked():
            context = await interaction_context(interaction, private=True)
            await interaction.response.send_message(
                catalog("voice", context.language).pgettext(
                    "already_refreshing", "The card is already refreshing."
                ),
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        async with self._action_lock:
            if self.is_finished():
                return
            await self._perform_locked(action, interaction)

    async def _perform_locked(
        self, action: ProfileAction, interaction: discord.Interaction
    ) -> None:
        try:
            if action is ProfileAction.DELETE:
                await self._delete(interaction)
            elif action is ProfileAction.REFRESH:
                await self._show(interaction)
            else:
                detail = ProfileDetail(action.value)
                if detail not in self.revealed_order:
                    await self._show(interaction, detail)
        except RenderBusyError:
            await send_profile_busy(interaction)
        except Exception:
            # This UI boundary owns retry feedback; no names or statistics in logs.
            logger.warning("Voice profile %s failed", action.value)
            logger.debug("Voice profile action failure", exc_info=True)
            context = await interaction_context(interaction, private=True)
            await FeedbackUI.send(
                interaction,
                feedback_type=FeedbackType.WARNING,
                description=catalog("voice", context.language).pgettext(
                    "refresh_failed",
                    "Could not refresh the card. Please try again.",
                ),
                ephemeral=True,
            )

    async def _show(
        self, interaction: discord.Interaction, detail: ProfileDetail | None = None
    ) -> bool:
        if self.is_finished():
            return False
        visible = tuple(self.revealed_order)
        if detail is None:
            prepared = await self._prepare(None, visible, True)
        else:
            source = self.slice
            if source is None:
                raise RuntimeError("Profile slice is unavailable")
            visible = (*visible, detail)
            requested = visible if self._uncertain else (detail,)
            prepared = await self._prepare(source, requested, self._uncertain)
        if self.is_finished():
            return False
        with ExitStack() as files:
            attachments = self._attachments(
                prepared, files, min(MEDIA_BYTE_LIMIT, interaction.filesize_limit)
            )
            message = await self._edit(interaction, attachments, visible, detail)
        if self.is_finished():
            return False
        self.message = message
        self.slice = prepared.source
        self._uncertain = False
        if detail is not None:
            self.remove_item(self.buttons[ProfileAction(detail.value)])
            self.revealed_order.append(detail)
        return True

    def _attachments(
        self, prepared: PreparedProfile, files: ExitStack, limit: int
    ) -> list[discord.Attachment | discord.File]:
        attachments: list[discord.Attachment | discord.File] = []
        if prepared.main is not None:
            identity = prepared.source.identity
            media = prepared.main.within(limit)
            description = VoiceMessages(catalog("voice", identity.language)).attachment(
                display_name=identity.display_name, guild_name=identity.guild_name
            )
            attachments.append(
                _file(files, media, f"voice-profile.{media.extension}", description)
            )
        elif self.message is not None:
            attachments.extend(retained_attachments(self.message))
        else:
            raise RuntimeError("Profile message is unavailable")
        for detail, media in prepared.details.items():
            attachments.append(
                _file(files, media.within(limit), f"voice-{detail.value}.png")
            )
        return attachments

    async def _edit(
        self,
        interaction: discord.Interaction,
        attachments: list[discord.Attachment | discord.File],
        visible: tuple[ProfileDetail, ...],
        detail: ProfileDetail | None,
    ) -> discord.InteractionMessage:
        self._pending_action = (
            ProfileAction(detail.value) if detail is not None else None
        )
        try:
            return await interaction.edit_original_response(
                attachments=attachments,
                embeds=[detail_embed(f"voice-{kind.value}.png") for kind in visible],
                view=self,
            )
        except discord.HTTPException as error:
            if error.status == 408 or error.status >= 500:
                self._uncertain = True
            raise
        except (Exception, asyncio.CancelledError):
            self._uncertain = True
            raise
        finally:
            self._pending_action = None

    async def _delete(self, interaction: discord.Interaction) -> None:
        if self.private:
            return
        try:
            await interaction.delete_original_response()
        except discord.NotFound:
            pass
        self.stop()

    @override
    def stop(self) -> None:
        self.slice = None
        self.message = None
        super().stop()

    @override
    async def on_timeout(self) -> None:
        message = self.message
        self.stop()
        async with self._action_lock:
            if message is None:
                return
            try:
                await message.edit(view=None)
            except discord.NotFound:
                pass
            except discord.HTTPException as error:
                logger.warning(
                    "Voice profile controls cleanup failed: HTTP %s", error.status
                )
                logger.debug("Profile controls cleanup traceback", exc_info=True)

    @override
    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        _item: discord.ui.Item[Self],
        /,
    ) -> None:
        await handle_app_command_error(interaction, error)


def _file(
    files: ExitStack, media: ProfileMedia, filename: str, description: str | None = None
) -> discord.File:
    buffer = files.enter_context(BytesIO(media.data))
    file = discord.File(buffer, filename=filename, description=description)
    files.callback(file.close)
    return file
