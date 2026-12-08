"""Ordered application extensions; each feature has exactly one registration.

Registration order is also the cog unload order during shutdown.
"""

EXTENSIONS: tuple[str, ...] = (
    "stupidbot.features.preferences.preferences_cog",
    "stupidbot.features.access.access_cog",
    "stupidbot.app.owner_cog",
    "stupidbot.features.birthdays.birthday_cog",
    "stupidbot.features.member_roles.member_roles_cog",
    "stupidbot.app.message_events_cog",
    "stupidbot.features.ask.ask_cog",
    "stupidbot.features.reports.report_cog",
    "stupidbot.features.wolfram.wolfram_cog",
    "stupidbot.features.command_help.command_help_cog",
    # Music unloads before the voice collector: its transport teardown runs while
    # the journal still admits observations, and the collector drains afterwards.
    "stupidbot.features.music.discord.music_cog",
    "stupidbot.features.voice.discord.collector_cog",
    "stupidbot.features.voice.discord.profile_cog",
)
