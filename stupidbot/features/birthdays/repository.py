"""Birthday settings and member operations over normalized, shared identities."""

import logging
import time
from datetime import date, datetime
from time import strptime
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from stupidbot.features.birthdays.dates import (
    DATE_FORMAT,
    format_storage_date,
    is_birthday_today,
)
from stupidbot.features.birthdays.local_time import birthday_timezone
from stupidbot.features.birthdays.models import (
    BirthdayDelivery,
    BirthdayGuildConfig,
    BirthdayUser,
)
from stupidbot.storage.database import Database
from stupidbot.storage.identity import (
    discord_id,
    ensure_channel,
    ensure_member,
    ensure_roles,
)
from stupidbot.storage.schema import (
    birthday_deliveries,
    birthday_history,
    birthday_settings,
    guild_preferences,
    member_birthdays,
    user_preferences,
)

logger = logging.getLogger(__name__)


async def _read(
    connection: AsyncConnection, key: int | None = None
) -> list[BirthdayGuildConfig]:
    query = select(
        birthday_settings.c.guild_id,
        birthday_settings.c.guild_name_hint,
        birthday_settings.c.channel_id,
        birthday_settings.c.birthday_role_id,
        birthday_settings.c.version,
    )
    if key is not None:
        query = query.where(birthday_settings.c.guild_id == key)
    rows = await connection.execute(query.order_by(birthday_settings.c.guild_id))
    configs = {
        guild_id: BirthdayGuildConfig(
            guild_id,
            name,
            channel_id,
            birthday_role_id=role_id,
            version=version,
        )
        for guild_id, name, channel_id, role_id, version in rows
    }
    if not configs:
        return []
    members = await connection.execute(
        select(
            member_birthdays.c.guild_id,
            member_birthdays.c.user_id,
            member_birthdays.c.display_name_hint,
            member_birthdays.c.birth_date,
            member_birthdays.c.version,
        )
        .where(member_birthdays.c.guild_id.in_(configs))
        .order_by(member_birthdays.c.guild_id, member_birthdays.c.position)
    )
    for guild_id, user_id, name, birthday, version in members:
        formatted_birthday = (
            format_storage_date(date.fromisoformat(birthday)) if birthday else ""
        )
        configs[guild_id].users[user_id] = BirthdayUser(
            user_id, name, formatted_birthday, version=version
        )
    history = await connection.execute(
        select(
            birthday_history.c.guild_id,
            birthday_history.c.user_id,
            birthday_history.c.value,
        )
        .where(birthday_history.c.guild_id.in_(configs))
        .order_by(
            birthday_history.c.guild_id,
            birthday_history.c.user_id,
            birthday_history.c.position,
        )
    )
    for guild_id, user_id, value in history:
        configs[guild_id].users[user_id].was_congrats.append(value)
    return list(configs.values())


class BirthdayRepository:
    """Return detached aggregates on reads; mutations target only affected rows.

    The shared database owns transaction admission. Version checks protect stale
    confirmations. No database transaction spans a Discord request.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    async def get(self, key: int) -> BirthdayGuildConfig | None:
        async with self._database.transaction() as connection:
            rows = await _read(connection, key)
            return rows[0] if rows else None

    async def get_all(self) -> list[BirthdayGuildConfig]:
        async with self._database.transaction() as connection:
            return await _read(connection)

    async def get_all_guild_ids(self) -> list[int]:
        async with self._database.transaction() as connection:
            return list(
                await connection.scalars(
                    select(birthday_settings.c.guild_id).order_by(
                        birthday_settings.c.guild_id
                    )
                )
            )

    async def set_user_birthday(
        self,
        guild_id: int,
        server_name: str,
        channel_id: int | None,
        user_id: int,
        user_name: str,
        birthday: str,
    ) -> None:
        """Set a calendar birthday without reloading history or changing settings."""
        birth_date = date(*strptime(birthday, DATE_FORMAT)[:3]).isoformat()
        async with self._database.transaction() as connection:
            await ensure_member(connection, guild_id, user_id)
            if channel_id is not None:
                await ensure_channel(connection, channel_id, guild_id)
            await connection.execute(
                insert(birthday_settings)
                .values(
                    guild_id=guild_id,
                    guild_name_hint=server_name,
                    channel_id=channel_id,
                    birthday_role_id=None,
                    version=1,
                )
                .on_conflict_do_nothing()
            )
            position = await connection.scalar(
                select(
                    func.coalesce(func.max(member_birthdays.c.position), -1) + 1
                ).where(member_birthdays.c.guild_id == guild_id)
            )
            statement = insert(member_birthdays).values(
                guild_id=guild_id,
                user_id=user_id,
                birth_date=birth_date,
                display_name_hint=user_name,
                position=position,
                version=1,
            )
            await connection.execute(
                statement.on_conflict_do_update(
                    index_elements=[
                        member_birthdays.c.guild_id,
                        member_birthdays.c.user_id,
                    ],
                    set_={
                        "birth_date": birth_date,
                        "display_name_hint": user_name,
                        "version": member_birthdays.c.version + 1,
                    },
                    where=member_birthdays.c.birth_date.is_distinct_from(birth_date)
                    | (member_birthdays.c.display_name_hint != user_name),
                )
            )

    async def configure_guild(
        self,
        guild_id: int,
        server_name: str,
        channel_id: int,
        birthday_role_id: int | None,
    ) -> None:
        """Change delivery settings without replacing members or history."""
        async with self._database.transaction() as connection:
            await ensure_channel(connection, channel_id, guild_id)
            if birthday_role_id is not None:
                await ensure_roles(connection, guild_id, (birthday_role_id,))
            statement = insert(birthday_settings).values(
                guild_id=guild_id,
                guild_name_hint=server_name,
                channel_id=channel_id,
                birthday_role_id=birthday_role_id,
                version=1,
            )
            await connection.execute(
                statement.on_conflict_do_update(
                    index_elements=[birthday_settings.c.guild_id],
                    set_={
                        "channel_id": channel_id,
                        "birthday_role_id": birthday_role_id,
                        "version": birthday_settings.c.version + 1,
                    },
                    where=birthday_settings.c.channel_id.is_distinct_from(channel_id)
                    | birthday_settings.c.birthday_role_id.is_distinct_from(
                        birthday_role_id
                    ),
                )
            )

    async def clear_user_birthday(
        self, guild_id: int, user_id: int, *, expected_version: int
    ) -> tuple[bool, bool]:
        """Return (settings exist, cleared), rejecting obsolete confirmations."""
        async with self._database.transaction() as connection:
            exists = await connection.scalar(
                select(birthday_settings.c.guild_id).where(
                    birthday_settings.c.guild_id == guild_id
                )
            )
            changed = await connection.scalar(
                member_birthdays.update()
                .where(
                    member_birthdays.c.guild_id == guild_id,
                    member_birthdays.c.user_id == user_id,
                    member_birthdays.c.version == expected_version,
                    member_birthdays.c.birth_date.is_not(None),
                )
                .values(birth_date=None, version=member_birthdays.c.version + 1)
                .returning(member_birthdays.c.user_id)
            )
            return exists is not None, changed is not None

    async def versions_current(
        self, guild_id: int, user_id: int, settings_version: int, birthday_version: int
    ) -> bool:
        """Recheck detached settings/member intent before an external role update."""
        async with self._database.transaction() as connection:
            return (
                await connection.scalar(
                    select(member_birthdays.c.user_id)
                    .join(
                        birthday_settings,
                        birthday_settings.c.guild_id == member_birthdays.c.guild_id,
                    )
                    .where(
                        member_birthdays.c.guild_id == guild_id,
                        member_birthdays.c.user_id == user_id,
                        member_birthdays.c.version == birthday_version,
                        birthday_settings.c.version == settings_version,
                    )
                )
                is not None
            )

    async def claim_delivery(self, claim: BirthdayDelivery) -> bool:
        """Claim a current due date, replacing only a definitely unsent obsolete claim.

        Replacement changes the operation token atomically. Uncertain and sent
        rows remain closed to retries; obsolete never means an attempted send.
        """
        async with self._database.transaction() as connection:
            if not await _delivery_current(connection, claim):
                return False
            marker = await connection.scalar(
                select(birthday_history.c.position)
                .where(
                    birthday_history.c.guild_id == claim.guild_id,
                    birthday_history.c.user_id == claim.user_id,
                    birthday_history.c.value == format_storage_date(claim.today),
                )
                .limit(1)
            )
            if marker is not None:
                return False
            statement = (
                insert(birthday_deliveries)
                .values(
                    guild_id=claim.guild_id,
                    user_id=claim.user_id,
                    calendar_date=claim.today.isoformat(),
                    operation_id=claim.operation_id,
                    settings_version=claim.settings_version,
                    birthday_version=claim.birthday_version,
                    status="claimed",
                    updated_us=time.time_ns() // 1000,
                )
                .on_conflict_do_update(
                    index_elements=[
                        birthday_deliveries.c.guild_id,
                        birthday_deliveries.c.user_id,
                        birthday_deliveries.c.calendar_date,
                    ],
                    set_={
                        "operation_id": claim.operation_id,
                        "settings_version": claim.settings_version,
                        "birthday_version": claim.birthday_version,
                        "status": "claimed",
                        "message_id": None,
                        "updated_us": time.time_ns() // 1000,
                    },
                    where=(birthday_deliveries.c.status == "obsolete")
                    & (birthday_deliveries.c.operation_id != claim.operation_id),
                )
                .returning(birthday_deliveries.c.operation_id)
            )
            return await connection.scalar(statement) == claim.operation_id

    async def begin_delivery(self, claim: BirthdayDelivery) -> bool:
        """Admit a send for the current local day and mark it potentially executed.

        Read preferences and recheck eligibility in the same transaction. The
        local-day cutoff applies at admission, before the external send.
        A process crash or cancellation after this commit leaves 'uncertain'. It
        must never trigger an automatic second send for the same calendar key.
        """
        async with self._database.transaction() as connection:
            current = (
                await _delivery_current(connection, claim)
                and await _delivery_local_date(connection, claim) == claim.today
            )
            changed = await connection.scalar(
                birthday_deliveries.update()
                .where(
                    birthday_deliveries.c.operation_id == claim.operation_id,
                    birthday_deliveries.c.status == "claimed",
                )
                .values(
                    status="uncertain" if current else "obsolete",
                    updated_us=time.time_ns() // 1000,
                )
                .returning(birthday_deliveries.c.operation_id)
            )
            return current and changed is not None

    async def finish_delivery(self, claim: BirthdayDelivery, message_id: int) -> None:
        """Confirm a send and append its presentation history atomically."""
        discord_id(message_id)
        async with self._database.transaction() as connection:
            changed = await connection.scalar(
                birthday_deliveries.update()
                .where(
                    birthday_deliveries.c.operation_id == claim.operation_id,
                    birthday_deliveries.c.status == "uncertain",
                )
                .values(
                    status="sent",
                    message_id=message_id,
                    updated_us=time.time_ns() // 1000,
                )
                .returning(birthday_deliveries.c.operation_id)
            )
            if changed is None:
                return
            exists = await connection.scalar(
                select(member_birthdays.c.user_id).where(
                    member_birthdays.c.guild_id == claim.guild_id,
                    member_birthdays.c.user_id == claim.user_id,
                )
            )
            if exists is None:
                return
            position = await connection.scalar(
                select(
                    func.coalesce(func.max(birthday_history.c.position), -1) + 1
                ).where(
                    birthday_history.c.guild_id == claim.guild_id,
                    birthday_history.c.user_id == claim.user_id,
                )
            )
            await connection.execute(
                insert(birthday_history).values(
                    guild_id=claim.guild_id,
                    user_id=claim.user_id,
                    position=position,
                    value=format_storage_date(claim.today),
                    origin="confirmed_send",
                )
            )

    async def _obsolete_delivery(
        self, claim: BirthdayDelivery, source_status: Literal["claimed", "uncertain"]
    ) -> None:
        async with self._database.transaction() as connection:
            await connection.execute(
                birthday_deliveries.update()
                .where(
                    birthday_deliveries.c.operation_id == claim.operation_id,
                    birthday_deliveries.c.status == source_status,
                )
                .values(status="obsolete", updated_us=time.time_ns() // 1000)
            )

    async def release_delivery(self, claim: BirthdayDelivery) -> None:
        """Release only this operation's claim if sending has not begun.

        The stored state decides whether retry is safe, including when a caller
        did not receive confirmation of a claim or begin transaction's commit.
        An old operation cannot release a replacement claim or an uncertain send.
        """
        await self._obsolete_delivery(claim, "claimed")

    async def reject_delivery(self, claim: BirthdayDelivery) -> None:
        """Mark an admitted send as unsent after an explicit refusal.

        Only the matching uncertain operation becomes obsolete, so a later
        check may claim it again while the local day is current. Ambiguous
        outcomes stay uncertain.
        """
        await self._obsolete_delivery(claim, "uncertain")

    async def recover_deliveries(self) -> None:
        """Release pre-send claims at startup before any delivery producers run.

        Uncertain and sent operations remain closed to automatic retries.
        Recovery requires exclusive application ownership of the database.
        """
        async with self._database.transaction() as connection:
            released = list(
                await connection.scalars(
                    birthday_deliveries.update()
                    .where(birthday_deliveries.c.status == "claimed")
                    .values(status="obsolete", updated_us=time.time_ns() // 1000)
                    .returning(birthday_deliveries.c.operation_id)
                )
            )
            uncertain = await connection.scalar(
                select(func.count())
                .select_from(birthday_deliveries)
                .where(birthday_deliveries.c.status == "uncertain")
            )
        if released:
            logger.info("Birthday recovery: %d pre-send claims released", len(released))
        if uncertain:
            logger.warning(
                "Birthday recovery: %d uncertain deliveries retained; automatic "
                "resend disabled",
                uncertain,
            )


async def _delivery_current(
    connection: AsyncConnection, claim: BirthdayDelivery
) -> bool:
    birthday = await connection.scalar(
        select(member_birthdays.c.birth_date)
        .join(
            birthday_settings,
            birthday_settings.c.guild_id == member_birthdays.c.guild_id,
        )
        .where(
            member_birthdays.c.guild_id == claim.guild_id,
            member_birthdays.c.user_id == claim.user_id,
            member_birthdays.c.version == claim.birthday_version,
            birthday_settings.c.version == claim.settings_version,
        )
    )
    return birthday is not None and is_birthday_today(
        format_storage_date(date.fromisoformat(birthday)), claim.today
    )


async def _delivery_local_date(
    connection: AsyncConnection, claim: BirthdayDelivery
) -> date:
    personal = select(user_preferences.c.timezone).where(
        user_preferences.c.subject_id == claim.user_id
    )
    server = select(guild_preferences.c.timezone).where(
        guild_preferences.c.subject_id == claim.guild_id
    )
    override = await connection.scalar(
        select(func.coalesce(personal.scalar_subquery(), server.scalar_subquery()))
    )
    return datetime.now(birthday_timezone(override)).date()
