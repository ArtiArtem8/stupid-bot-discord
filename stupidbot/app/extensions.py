"""Ordered application extensions; each feature has exactly one registration."""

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
    # Keep the voice journal open while music tears down its transport.
    "stupidbot.features.music.discord.music_cog",
    "stupidbot.features.voice.discord.collector_cog",
    "stupidbot.features.voice.discord.profile_cog",
)
