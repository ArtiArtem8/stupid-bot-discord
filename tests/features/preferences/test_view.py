"""Exercise the editor's observable save, authorization and expiration behavior."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import override
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, PropertyMock, patch
from zoneinfo import ZoneInfo

import discord

from stupidbot.features.preferences.models import Preferences, PreferenceScope
from stupidbot.features.preferences.preferences_cog import open_settings
from stupidbot.features.preferences.repository import PreferencesRepository
from stupidbot.features.preferences.view import (
    LanguageSelect,
    SettingsView,
    TimezoneModal,
    TimezoneSelect,
)
from stupidbot.i18n.policy import Language, PresentationContext
from tests.features.preferences.fixtures import interaction
from tests.storage.fixtures import temporary_database


class SettingsViewTests(IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self) -> None:
        _, database = await temporary_database(self)
        self.repository = PreferencesRepository(database)
        self.view = SettingsView(
            owner_id=10,
            scope=PreferenceScope.USER,
            subject_id=10,
            repository=self.repository,
            initial=Preferences(),
            context=PresentationContext(Language.RU, ZoneInfo("UTC")),
            audience_locale="en-US",
            fallback_timezone=ZoneInfo("UTC"),
        )
        self.addCleanup(self.view.stop)

    async def test_language_reset_keeps_zone_and_editor_language(self) -> None:
        self.view.proposed = Preferences(Language.EN, "Asia/Krasnoyarsk")
        selector = LanguageSelect(self.view)
        with patch.object(
            LanguageSelect,
            "values",
            new_callable=PropertyMock,
            return_value=["discord"],
        ):
            await selector.callback(interaction())
        self.assertIsNone(self.view.proposed.language)
        self.assertEqual(self.view.proposed.timezone, "Asia/Krasnoyarsk")
        self.assertEqual(self.view.context.language, Language.RU)
        self.assertIn("Ваши настройки", str(self.view.to_components()))
        self.assertEqual(
            await self.repository.get(PreferenceScope.USER, 10), Preferences()
        )

    async def test_korean_selection_previews_and_saves_in_the_original_panel(
        self,
    ) -> None:
        self.view.proposed = Preferences(timezone="Asia/Seoul")
        selector = LanguageSelect(self.view)
        options = [(o.label, o.value) for o in selector.options]
        self.assertIn(("Наш", "ru-x-nash"), options)
        self.assertIn(("Древний русъ", "ru-x-ded"), options)
        self.assertIn(("Увусский", "ru-x-uwu"), options)
        self.assertIn(("Мринглиш · MrrEnglish", "en-x-uwu"), options)
        self.assertIn(("한국어", "ko"), options)
        with patch.object(
            LanguageSelect, "values", new_callable=PropertyMock, return_value=["ko"]
        ):
            await selector.callback(interaction())
        self.assertIn("한국어", str(self.view.to_components()))
        self.assertEqual(self.view.context.language, Language.RU)
        await self.view.save(interaction())
        self.assertEqual(
            await self.repository.get(PreferenceScope.USER, 10),
            Preferences(Language.KO, "Asia/Seoul", 1),
        )

    async def test_commit_failure_never_claims_success(self) -> None:
        self.view.proposed = Preferences(Language.EN)
        request = interaction()
        with patch.object(self.repository, "save", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                await self.view.save(request)
        request.response.defer.assert_awaited_once()
        request.edit_original_response.assert_not_awaited()
        self.assertFalse(self.view.closed)
        self.assertFalse(self.view.saving)

    async def test_offset_choices_match_their_labels_in_winter_and_summer(self) -> None:
        selector = TimezoneSelect(self.view)
        self.assertEqual(len(selector.options), 25)
        offsets = []
        for option in selector.options[:-1]:
            hours = int(option.label.removeprefix("UTC") or "0")
            offsets.append(hours)
            zone = ZoneInfo(option.value)
            for month in (1, 7):
                with self.subTest(label=option.label, month=month):
                    instant = datetime(2026, month, 15, tzinfo=UTC)
                    self.assertEqual(
                        instant.astimezone(zone).utcoffset(), timedelta(hours=hours)
                    )
        self.assertEqual(offsets, list(range(-11, 13)))
        self.assertEqual(selector.options[-1].value, "other")

    async def test_selecting_offset_previews_then_commits_without_changing_language(
        self,
    ) -> None:
        self.view.proposed = Preferences(Language.EN)
        selector = TimezoneSelect(self.view)
        with patch.object(
            TimezoneSelect,
            "values",
            new_callable=PropertyMock,
            return_value=["Etc/GMT-3"],
        ):
            request = interaction()
            await selector.callback(request)
        request.response.edit_message.assert_awaited_once_with(view=self.view)
        self.assertEqual(self.view.proposed, Preferences(Language.EN, "Etc/GMT-3"))
        self.assertIn("UTC+3", str(self.view.to_components()))
        self.assertEqual(
            await self.repository.get(PreferenceScope.USER, 10), Preferences()
        )
        await self.view.save(interaction())
        self.assertEqual(
            await self.repository.get(PreferenceScope.USER, 10),
            Preferences(Language.EN, "Etc/GMT-3", 1),
        )

    async def test_other_timezone_opens_modal_without_changing_pending_values(
        self,
    ) -> None:
        self.view.proposed = Preferences(Language.EN, "Asia/Kolkata")
        selector = TimezoneSelect(self.view)
        self.assertTrue(selector.options[-1].default)
        self.assertEqual(selector.options[-1].description, "Asia/Kolkata")
        with patch.object(
            TimezoneSelect, "values", new_callable=PropertyMock, return_value=["other"]
        ):
            request = interaction()
            request.response.send_modal = AsyncMock()
            await selector.callback(request)
        modal = request.response.send_modal.call_args.args[0]
        self.assertIsInstance(modal, TimezoneModal)
        self.addCleanup(modal.stop)
        self.assertEqual(self.view.proposed, Preferences(Language.EN, "Asia/Kolkata"))
        request.response.edit_message.assert_not_awaited()

    async def test_reset_stages_both_defaults_and_preserves_revision_until_save(
        self,
    ) -> None:
        saved = await self.repository.save(
            PreferenceScope.USER, 10, Preferences(Language.RU, "Europe/Moscow")
        )
        self.view.proposed = saved
        await self.view.reset(interaction())
        self.assertEqual(self.view.proposed, Preferences(revision=saved.revision))
        self.assertEqual(await self.repository.get(PreferenceScope.USER, 10), saved)
        self.assertEqual(self.view.context.language, Language.RU)
        preview = str(self.view.to_components())
        self.assertIn("English", preview)
        self.assertIn("UTC", preview)
        await self.view.save(interaction())
        self.assertEqual(
            await self.repository.get(PreferenceScope.USER, 10), Preferences(revision=2)
        )

    async def test_cancelling_reset_preserves_saved_overrides(self) -> None:
        saved = await self.repository.save(
            PreferenceScope.USER, 10, Preferences(Language.EN, "Europe/Moscow")
        )
        self.view.proposed = saved
        await self.view.reset(interaction())
        await self.view.cancel(interaction())
        self.assertEqual(await self.repository.get(PreferenceScope.USER, 10), saved)

    async def test_personal_panel_reset_previews_inherited_server_timezone(
        self,
    ) -> None:
        saved = await self.repository.save(
            PreferenceScope.USER, 10, Preferences(Language.EN, "Etc/GMT+2")
        )
        await self.repository.save(
            PreferenceScope.GUILD, 20, Preferences(Language.RU, "Etc/GMT-3")
        )
        request = interaction()
        request.client.preferences_repository = self.repository
        await open_settings(request, self.repository, PreferenceScope.USER)
        panel = request.edit_original_response.call_args.kwargs["view"]
        if not isinstance(panel, SettingsView):
            self.fail("Expected a settings panel")
        self.addCleanup(panel.stop)
        self.assertIn("UTC-2", str(panel.to_components()))
        await panel.reset(interaction())
        self.assertIn("UTC+3", str(panel.to_components()))
        self.assertEqual(panel.context.language, Language.EN)
        self.assertEqual(await self.repository.get(PreferenceScope.USER, 10), saved)

    async def test_acknowledgement_failure_releases_save_state_without_writing(
        self,
    ) -> None:
        self.view.proposed = Preferences(Language.EN)
        for error in (OSError("unavailable"), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                request = interaction()
                request.response.defer.side_effect = error
                with self.assertRaises(type(error)):
                    await self.view.save(request)
                self.assertFalse(self.view.saving)
                self.assertFalse(self.view.closed)
                request.edit_original_response.assert_not_awaited()
                self.assertEqual(
                    await self.repository.get(PreferenceScope.USER, 10), Preferences()
                )
        await self.view.save(interaction())
        self.assertEqual(
            await self.repository.get(PreferenceScope.USER, 10),
            Preferences(Language.EN, revision=1),
        )

    async def test_conflict_shows_current_values_without_overwriting_them(self) -> None:
        saved = await self.repository.save(
            PreferenceScope.USER, 10, Preferences(Language.EN, "Europe/London")
        )
        self.view.proposed = Preferences(Language.RU)
        await self.view.save(interaction())
        self.assertEqual(await self.repository.get(PreferenceScope.USER, 10), saved)
        self.assertTrue(self.view.closed)
        self.assertIn("Europe/London", str(self.view.to_components()))
        self.assertIn("English", str(self.view.to_components()))

    async def test_unauthorized_user_gets_private_reply_in_their_language(self) -> None:
        request = interaction(11)
        self.assertFalse(await self.view.interaction_check(request))
        request.response.send_message.assert_awaited_once_with(
            "This panel belongs to someone else. Open /customize-me.", ephemeral=True
        )

    async def test_server_permission_is_checked_again_for_components(self) -> None:
        self.view.scope = PreferenceScope.GUILD
        self.view.subject_id = 20
        request = interaction()
        request.permissions = discord.Permissions.none()
        self.assertFalse(await self.view.interaction_check(request))
        request.response.send_message.assert_awaited_once()

    async def test_modal_rejects_invalid_zone_and_cannot_change_closed_panel(
        self,
    ) -> None:
        modal = TimezoneModal(self.view)
        self.addCleanup(modal.stop)
        with patch.object(
            discord.ui.TextInput,
            "value",
            new_callable=PropertyMock,
            return_value="Bad/Zone",
        ):
            request = interaction()
            await modal.on_submit(request)
        self.assertIsNone(self.view.proposed.timezone)
        request.response.send_message.assert_awaited_once()
        await self.view.on_timeout()
        with patch.object(
            discord.ui.TextInput,
            "value",
            new_callable=PropertyMock,
            return_value="Europe/Moscow",
        ):
            await modal.on_submit(interaction())
        self.assertIsNone(self.view.proposed.timezone)
        self.assertTrue(self.view.is_finished())

    async def test_cancel_closes_panel_without_saving_pending_changes(self) -> None:
        self.view.proposed = replace(self.view.proposed, timezone="Europe/Moscow")
        request = interaction()

        await self.view.cancel(request)

        self.assertTrue(self.view.closed)
        self.assertTrue(self.view.is_finished())
        request.response.edit_message.assert_awaited_once_with(view=self.view)
        request.response.defer.assert_not_awaited()
        request.edit_original_response.assert_not_awaited()
        self.assertEqual(
            await self.repository.get(PreferenceScope.USER, 10), Preferences()
        )

    async def test_cancel_rejects_save_while_discord_response_is_pending(self) -> None:
        self.view.proposed = Preferences(Language.EN, "Europe/Moscow")
        request = interaction()
        response_started = asyncio.Event()
        release_response = asyncio.Event()

        async def respond(**_kwargs: object) -> None:
            response_started.set()
            await release_response.wait()

        request.response.defer.side_effect = respond
        request.response.edit_message.side_effect = respond
        task = asyncio.create_task(self.view.cancel(request))
        try:
            await response_started.wait()
            save_request = interaction()
            allowed = await self.view.interaction_check(save_request)
            if allowed:
                await self.view.save(save_request)
            self.assertEqual(
                await self.repository.get(PreferenceScope.USER, 10), Preferences()
            )
            self.assertFalse(allowed)
            save_request.response.send_message.assert_awaited_once()
        finally:
            release_response.set()
            await task

    async def test_timeout_removes_controls_without_saving_pending_changes(
        self,
    ) -> None:
        self.view.proposed = Preferences(Language.EN, "Europe/Moscow")
        request = interaction()
        self.view.message = request.message
        request.message.edit = AsyncMock()

        await self.view.on_timeout()

        self.assertTrue(self.view.closed)
        self.assertTrue(self.view.is_finished())
        self.assertTrue(
            all(isinstance(item, discord.ui.TextDisplay) for item in self.view.children)
        )
        request.message.edit.assert_awaited_once_with(view=self.view)
        self.assertEqual(
            await self.repository.get(PreferenceScope.USER, 10), Preferences()
        )

    async def test_save_confirms_committed_values(self) -> None:
        self.view.proposed = Preferences(Language.EN, "Europe/Moscow")
        request = interaction()
        await self.view.save(request)

        request.response.defer.assert_awaited_once()
        request.edit_original_response.assert_awaited_once_with(view=self.view)
        request.response.edit_message.assert_not_awaited()
        self.assertEqual(
            await self.repository.get(PreferenceScope.USER, 10),
            Preferences(Language.EN, "Europe/Moscow", 1),
        )
        self.assertIn("Настройки сохранены", str(self.view.to_components()))
