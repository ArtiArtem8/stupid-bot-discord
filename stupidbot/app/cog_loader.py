import asyncio
import logging
import time
from pathlib import Path

from discord.ext import commands

from stupidbot.app.extensions import EXTENSIONS
from stupidbot.common.health import ComponentHealth, TaskHealth

logger = logging.getLogger(__name__)


class CogLoader:
    """Load registered cogs and own the optional entry-file watcher lifetime."""

    def __init__(self, bot: commands.Bot, watch: bool = False) -> None:
        self.bot = bot
        self.enable_watch = watch
        self._watcher_task: asyncio.Task[None] | None = None

    @property
    def runtime_health(self) -> ComponentHealth:
        """Distinguish a disabled watcher from one that unexpectedly stopped."""
        if not self.enable_watch:
            return ComponentHealth(True)
        task = self._watcher_task
        running = task is not None and not task.done()
        failed = (
            task is not None
            and task.done()
            and not task.cancelled()
            and task.exception() is not None
        )
        return ComponentHealth(running, (TaskHealth("cog_watcher", running, failed),))

    async def load_cogs(self) -> None:
        for module_name in EXTENSIONS:
            logger.debug("Loading: %s", module_name)
            await self.bot.load_extension(module_name)
            logger.info("Loaded: %s", module_name)

    def start_watcher(self) -> None:
        if self.enable_watch:
            self._watcher_task = asyncio.create_task(self._cog_watcher())
            logger.info("Cog watcher enabled (argument provided).")

    async def close(self) -> None:
        """Stop the watcher before the bot unloads cogs."""
        task = self._watcher_task
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _cog_watcher(self) -> None:
        """Watch loaded extension entry files; imported modules/assets need restart."""
        logger.info("Watching for changes...")
        last_check = time.time()
        while True:
            extensions: set[str] = set()
            for name, module in self.bot.extensions.items():
                try:
                    if (
                        module.__file__
                        and Path(module.__file__).stat().st_mtime > last_check
                    ):
                        extensions.add(name)
                except OSError:
                    pass
            for ext in extensions:
                try:
                    await self.bot.reload_extension(ext)
                    logger.info("Reloaded %s", ext)
                except Exception:
                    logger.exception("Failed to reload %s", ext)
            last_check = time.time()
            await asyncio.sleep(1)
