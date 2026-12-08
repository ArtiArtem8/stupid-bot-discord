"""Profile publication through real replay and builders with controlled Discord I/O."""

import asyncio
import unittest
from datetime import datetime
from typing import override
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from stupidbot.discord_ui.feedback import FeedbackUI
from stupidbot.features.voice.discord import profile_cog as cog_module
from stupidbot.features.voice.discord.view import ProfileAction, VoiceProfileView
from stupidbot.features.voice.facts import VoiceCheckpoint, VoiceSnapshot
from stupidbot.features.voice.profile.build import build_profile, companion_colors
from stupidbot.features.voice.profile.details import ActivityDetail, XpDetail
from stupidbot.features.voice.profile.media import ProfileMedia
from stupidbot.features.voice.profile.model import VoiceProfile
from stupidbot.features.voice.profile.presentation import (
    CardIdentity,
    DetailIdentity,
    PeoplePresentation,
)
from stupidbot.features.voice.repository import VoiceRepository
from stupidbot.features.voice.runtime import VoiceAnalytics
from tests.features.voice.discord.test_profile_cog import (
    interaction,
    invoke,
    profile_cog,
)
from tests.features.voice.fixtures import at, example, human, reconnect_records, record
from tests.storage.fixtures import temporary_database


class ProfileMessage:
    """Apply edits, give embeds CDN IDs, and optionally lose the receipt after apply."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.ids: dict[int, bytes] = {}
        self.embeds: list[str] = []
        self.controls: list[dict[str, object]] = []
        self.uploaded: list[str] = []
        self.lose_receipt = False
        self.next_id = 100

    async def edit(
        self,
        *,
        attachments: list[discord.Attachment | discord.File],
        embeds: list[discord.Embed],
        view: VoiceProfileView,
    ) -> MagicMock:
        files: dict[str, bytes] = {}
        identifiers: dict[str, int] = {}
        self.uploaded = []
        for element in attachments:
            if isinstance(element, discord.File):
                self.next_id += 1
                identifiers[element.filename] = self.next_id
                files[element.filename] = element.fp.read()
                self.uploaded.append(element.filename)
            else:
                identifiers[element.filename] = element.id
                files[element.filename] = self.ids[element.id]
        message = MagicMock(spec=discord.InteractionMessage, embeds=[], attachments=[])
        message.channel.id = 42
        self.embeds = [
            (embed.image.url or "").removeprefix("attachment://") for embed in embeds
        ]
        for name in self.embeds:
            message.embeds.append(
                discord.Embed().set_image(
                    url=f"https://cdn.discordapp.com/attachments/42/{identifiers[name]}/{name}"
                )
            )
        for name in files.keys() - self.embeds:
            message.attachments.append(
                MagicMock(spec=discord.Attachment, id=identifiers[name], filename=name)
            )
        self.files = files
        self.ids = {identifiers[name]: data for name, data in files.items()}
        self.controls = view.to_components()
        if self.lose_receipt:
            self.lose_receipt = False
            raise TimeoutError("Reply lost after applying the edited message")
        return message


class TestProfilePublication(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self) -> None:
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        self.analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(self.analytics.close)
        await store.append(
            "initial",
            [
                record(0, VoiceSnapshot((human(10), human(11))), guild=42),
                record(1200, VoiceCheckpoint(), guild=42),
            ],
        )
        await self.analytics.start()
        self.item = interaction()
        self.item.guild.icon = None
        self.item.user.display_avatar.with_format.return_value.read = AsyncMock(
            return_value=b"avatar"
        )
        self.cog = profile_cog(self.item)
        self.cog.bot.voice_analytics = self.analytics
        self.addAsyncCleanup(self.cog.cog_unload)
        self.remote = ProfileMessage()
        self.item.edit_original_response.side_effect = self.remote.edit
        self.now = self.enterContext(
            patch.object(cog_module, "datetime", wraps=datetime)
        )
        self.now.now.return_value = at(1200)
        self.main = self.enterContext(
            patch.object(self.cog._media_renderer, "render", side_effect=self._main)
        )
        self.activity = self.enterContext(
            patch.object(
                self.cog._media_renderer, "render_activity", side_effect=self._activity
            )
        )
        self.xp = self.enterContext(
            patch.object(self.cog._media_renderer, "render_xp", side_effect=self._xp)
        )
        self.enterContext(
            patch.object(
                self.cog._media_renderer, "render_people", side_effect=self._people
            )
        )
        await invoke(self.cog, self.item, private=False)
        self.view: VoiceProfileView = self.item.edit_original_response.call_args.kwargs[
            "view"
        ]

    @staticmethod
    def _main(profile: VoiceProfile, _identity: CardIdentity) -> ProfileMedia:
        labels = f"M {int(profile.total_voice_seconds)} {profile.total_xp}".encode()
        return ProfileMedia(labels + bytes(40), "webp", labels)

    @staticmethod
    def _activity(detail: ActivityDetail, _identity: DetailIdentity) -> ProfileMedia:
        return ProfileMedia(f"A {int(detail.presence.total_seconds)}".encode(), "png")

    @staticmethod
    def _xp(detail: XpDetail, _identity: DetailIdentity) -> ProfileMedia:
        return ProfileMedia(f"X {int(detail.breakdown.total)}".encode(), "png")

    @staticmethod
    def _people(
        presentation: PeoplePresentation, _identity: DetailIdentity
    ) -> ProfileMedia:
        seconds = presentation.detail.companions[0].shared_seconds
        return ProfileMedia(f"P {int(seconds)}".encode(), "png")

    async def _advance(self) -> None:
        await self.analytics.append(
            "later", [record(3600, VoiceCheckpoint(), guild=42)]
        )
        self.now.now.return_value = at(3700)

    async def _click(self, action: ProfileAction, *, limit: int = 1024) -> MagicMock:
        item = interaction()
        item.filesize_limit = limit
        item.edit_original_response.side_effect = self.remote.edit
        await self.view.perform(action, item)
        return item

    def _assert_totals(self, main: str, seconds: int) -> None:
        expected = f"M {seconds} ".encode()
        headline = self.remote.files[main].rstrip(b"\0")
        self.assertTrue(headline.startswith(expected))
        if "voice-xp.png" in self.remote.files:
            self.assertEqual(
                self.remote.files["voice-xp.png"], b"X " + headline[len(expected) :]
            )
        if "voice-activity.png" in self.remote.files:
            self.assertEqual(
                self.remote.files["voice-activity.png"], f"A {seconds}".encode()
            )

    async def test_open_new_facts_reveal_then_refresh_all_displayed_cards(self) -> None:
        self._assert_totals("voice-profile.webp", 1200)
        await self._advance()
        with patch.object(
            self.analytics, "snapshot", wraps=self.analytics.snapshot
        ) as snapshot:
            await self._click(ProfileAction.XP)
            await self._click(ProfileAction.PEOPLE)
            await self._click(ProfileAction.ACTIVITY)
            snapshot.assert_not_awaited()
            self._assert_totals("voice-profile.webp", 1200)
            self.assertEqual(self.remote.files["voice-people.png"], b"P 1200")
            self.assertEqual(self.remote.uploaded, ["voice-activity.png"])
            self.assertEqual(
                self.activity.call_args.args[0].period.time_range.end, at(1200)
            )
            self.assertEqual(self.xp.call_args.args[0].period.time_range.end, at(1200))
            self.main.assert_awaited_once()
            await self._click(ProfileAction.REFRESH)
            snapshot.assert_awaited_once_with(42)
        self._assert_totals("voice-profile.webp", 3600)
        self.assertEqual(self.remote.files["voice-people.png"], b"P 3600")
        self.assertEqual(
            self.remote.uploaded,
            [
                "voice-profile.webp",
                "voice-xp.png",
                "voice-people.png",
                "voice-activity.png",
            ],
        )
        self.assertEqual(
            self.remote.embeds,
            ["voice-xp.png", "voice-people.png", "voice-activity.png"],
        )
        controls = self.remote.controls[0]["components"]
        self.assertEqual(
            controls,
            [
                self.view.buttons[action].to_component_dict()
                for action in (ProfileAction.REFRESH, ProfileAction.DELETE)
            ],
        )

    async def test_reveal_retains_observed_view_until_refresh_credits_gap(self) -> None:
        confirmed = self.view.slice
        if confirmed is None:
            self.fail("Opening the profile should publish a slice")
        await self.analytics.append(
            "reconnect",
            reconnect_records(
                1200, 1500, (human(10), human(11)), guild=42, sequence=12001
            ),
        )
        self.now.now.return_value = at(1500)
        await self._click(ProfileAction.XP)
        await self._click(ProfileAction.ACTIVITY)
        self.assertIs(self.view.slice, confirmed)
        self._assert_totals("voice-profile.webp", 1200)
        await self._click(ProfileAction.REFRESH)
        self._assert_totals("voice-profile.webp", 1500)
        refreshed = self.view.slice
        if refreshed is None:
            self.fail("Refreshing the profile should publish a slice")
        self.assertFalse(confirmed.timeline.inferred_coverage)
        self.assertEqual(len(refreshed.timeline.inferred_coverage), 1)
        self.assertEqual(self.xp.call_args.args[0].period.observed_seconds, 1200)

    async def test_unknown_refresh_reveal_republishes_pinned_slice_with_png_fallback(
        self,
    ) -> None:
        await self._click(ProfileAction.XP)
        confirmed = self.view.slice
        await self._advance()
        self.remote.lose_receipt = True
        with patch.object(FeedbackUI, "send", AsyncMock()) as feedback:
            await self._click(ProfileAction.REFRESH)
        feedback.assert_awaited_once()
        self._assert_totals("voice-profile.webp", 3600)
        self.assertIs(self.view.slice, confirmed)
        with patch.object(
            self.analytics, "snapshot", wraps=self.analytics.snapshot
        ) as snapshot:
            await self._click(ProfileAction.ACTIVITY, limit=20)
            snapshot.assert_not_awaited()
        self.assertEqual(
            self.remote.uploaded,
            ["voice-profile.png", "voice-xp.png", "voice-activity.png"],
        )
        self._assert_totals("voice-profile.png", 1200)
        self.assertIs(self.view.slice, confirmed)
        await self._click(ProfileAction.REFRESH)
        self._assert_totals("voice-profile.webp", 3600)

    async def test_failed_preparation_keeps_prior_publication_usable(self) -> None:
        await self._click(ProfileAction.ACTIVITY)
        previous = self.view.slice
        files = self.remote.files.copy()
        await self._advance()
        self.activity.side_effect = RuntimeError("native render failed")
        with patch.object(FeedbackUI, "send", AsyncMock()) as feedback:
            refresh = await self._click(ProfileAction.REFRESH)
        refresh.edit_original_response.assert_not_awaited()
        feedback.assert_awaited_once()
        self.assertIs(self.view.slice, previous)
        self.assertEqual(self.remote.files, files)
        await self._click(ProfileAction.XP)
        self.assertEqual(self.remote.uploaded, ["voice-xp.png"])
        self._assert_totals("voice-profile.webp", 1200)

    async def test_unload_during_edit_ignores_late_receipt_and_retires_view(
        self,
    ) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        item = interaction()

        async def hold(**_payload: object) -> MagicMock:
            started.set()
            await release.wait()
            return MagicMock(spec=discord.InteractionMessage)

        item.edit_original_response.side_effect = hold
        action = asyncio.create_task(self.view.perform(ProfileAction.XP, item))
        try:
            await asyncio.wait_for(started.wait(), 5)
            await self.cog.cog_unload()
            self.assertIsNone(self.view.slice)
            self.assertTrue(self.view.is_finished())
        finally:
            release.set()
            await action
        self.assertIsNone(self.view.slice)
        self.assertIsNone(self.view.message)
        after = await self._click(ProfileAction.REFRESH)
        after.edit_original_response.assert_not_awaited()


class TestCompanionColors(unittest.TestCase):
    def test_companion_palette_uses_same_lifetime_progression(self) -> None:
        timeline = example()
        self.assertEqual(
            companion_colors(timeline, [2, 3], 1, at(1000)),
            {
                user: build_profile(
                    timeline, user, 1, "UTC", as_of=at(1000)
                ).appearance.color
                for user in (2, 3)
            },
        )
