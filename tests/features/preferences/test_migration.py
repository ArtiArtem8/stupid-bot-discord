"""Preserve feature data and settings across explicit presentation migrations."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from sqlalchemy import insert, text
from sqlalchemy.exc import IntegrityError

from stupidbot.common.asyncio import run_in_thread
from stupidbot.features.music.repository import VolumeData, VolumeRepository
from stupidbot.features.preferences.models import (
    PreferenceConflictError,
    Preferences,
    PreferenceScope,
)
from stupidbot.features.preferences.repository import PreferencesRepository
from stupidbot.i18n.policy import Language
from stupidbot.storage.database import Database, migrate, open_engine, validate_schema
from stupidbot.storage.schema import guild_preferences, user_preferences


@asynccontextmanager
async def _database_at(path: Path, revision: str = "head") -> AsyncGenerator[Database]:
    await run_in_thread(lambda: migrate(path, revision))
    database = Database(open_engine(path))
    try:
        yield database
    finally:
        await database.close()


class PreferencesMigrationTests(IsolatedAsyncioTestCase):
    async def test_language_upgrade_preserves_overrides_revisions_and_reminders(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "old.sqlite"
            now = datetime(2026, 10, 13, tzinfo=UTC)
            async with _database_at(path, "0004_preferences") as old:
                repository = PreferencesRepository(old)
                user = await repository.save(
                    PreferenceScope.USER, 10, Preferences(Language.EN, "Asia/Seoul")
                )
                guild = await repository.save(
                    PreferenceScope.GUILD, 20, Preferences(Language.RU, "UTC")
                )
                await repository.reserve_prompt_if_due(30, now)
                reservation = await repository.reserve_prompt_if_due(30, now)
                if reservation is None:
                    self.fail("Second use must reserve a reminder")
            async with _database_at(path, "0005_korean") as korean:
                korean_user = await PreferencesRepository(korean).save(
                    PreferenceScope.USER, 11, Preferences(Language.KO, "Asia/Seoul")
                )
            async with _database_at(path) as upgraded:
                await validate_schema(upgraded)
                repository = PreferencesRepository(upgraded)
                self.assertEqual(await repository.get(PreferenceScope.USER, 10), user)
                self.assertEqual(await repository.get(PreferenceScope.GUILD, 20), guild)
                self.assertEqual(
                    await repository.get(PreferenceScope.USER, 11), korean_user
                )
                self.assertTrue(await repository.answer_prompt(reservation, never=True))
                for scope, subject_id, previous, language in (
                    (PreferenceScope.USER, 10, user, Language.NASH),
                    (PreferenceScope.GUILD, 20, guild, Language.DED),
                ):
                    saved = await repository.save(
                        scope,
                        subject_id,
                        Preferences(language, previous.timezone, previous.revision),
                    )
                    self.assertEqual(saved.revision, previous.revision + 1)
                    self.assertEqual(await repository.get(scope, subject_id), saved)
                    with self.assertRaises(PreferenceConflictError):
                        await repository.save(scope, subject_id, previous)
                for scope in (PreferenceScope.USER, PreferenceScope.GUILD):
                    for subject_id, variant in (
                        (30, Language.UWU),
                        (31, Language.MRINGLISH),
                    ):
                        saved = await repository.save(
                            scope, subject_id, Preferences(variant)
                        )
                        self.assertEqual(saved.language, variant)
                        self.assertEqual(await repository.get(scope, subject_id), saved)
                for table in (user_preferences, guild_preferences):
                    with self.assertRaises(IntegrityError):
                        async with upgraded.transaction() as connection:
                            await connection.execute(
                                table.update().values(language="unsupported")
                            )
                    with self.assertRaises(IntegrityError):
                        async with upgraded.transaction() as connection:
                            await connection.execute(table.update().values(revision=0))
                    with self.assertRaises(IntegrityError):
                        async with upgraded.transaction() as connection:
                            await connection.execute(
                                insert(table).values(
                                    subject_id=999, language="ko", revision=1
                                )
                            )
                async with upgraded.transaction() as connection:
                    violations = await connection.execute(
                        text("PRAGMA foreign_key_check")
                    )
                    self.assertEqual(violations.all(), [])

    async def test_upgrade_preserves_volume_and_adds_no_implicit_overrides(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "old.sqlite"
            async with _database_at(path, "0003_application") as old:
                await VolumeRepository(old).save(VolumeData(10, 42))
                with self.assertRaisesRegex(RuntimeError, "Unsupported SQLite schema"):
                    await validate_schema(old)
            async with _database_at(path) as upgraded:
                await validate_schema(upgraded)
                self.assertEqual(await VolumeRepository(upgraded).get_volume(10), 42)
                self.assertEqual(
                    await PreferencesRepository(upgraded).get(
                        PreferenceScope.GUILD, 10
                    ),
                    Preferences(),
                )
