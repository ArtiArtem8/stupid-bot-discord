"""PNG and lossless WebP delivery, with bounded work and explicit PNG fallback."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable, Hashable
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from time import monotonic, perf_counter
from typing import Literal

from PIL import Image, features

from stupidbot.common.asyncio import run_in_thread
from stupidbot.features.voice.profile.appearance import LevelTier
from stupidbot.features.voice.profile.details import ActivityDetail, XpDetail
from stupidbot.features.voice.profile.model import VoiceProfile
from stupidbot.features.voice.profile.presentation import (
    DetailIdentity,
    PeoplePresentation,
)
from stupidbot.features.voice.profile.rendering.design import profile_labels
from stupidbot.features.voice.profile.rendering.detail_renderer import (
    DetailCardRenderer,
)
from stupidbot.features.voice.profile.rendering.raster import NativeRasterizer
from stupidbot.features.voice.profile.rendering.svg_renderer import (
    CardIdentity,
    PreparedCard,
    SvgProfileRenderer,
)
from stupidbot.i18n.catalog import catalog

logger = logging.getLogger(__name__)
ANIMATED_TIERS = frozenset(
    (
        LevelTier.EPIC,
        LevelTier.MYTHIC,
        LevelTier.LEGENDARY,
        LevelTier.ASCENDANT,
        LevelTier.TRANSCENDENT,
    )
)
MEDIA_BYTE_LIMIT = 5 * 1024 * 1024
_DEGRADED_TTL = 15


class RenderBusyError(RuntimeError):
    """Profile preparation or rendering cannot admit this request."""


@dataclass(frozen=True, slots=True)
class ProfileMedia:
    """Immutable attachment data; keep the prepared still for upload fallback."""

    data: bytes
    extension: Literal["png", "webp"]
    still_png: bytes = b""

    def within(self, byte_limit: int) -> ProfileMedia:
        if len(self.data) <= byte_limit:
            return self
        if self.still_png and len(self.still_png) <= byte_limit:
            return ProfileMedia(self.still_png, "png")
        raise ValueError("Profile image exceeds the attachment budget")


class _MediaCache:
    """Retain rendered bytes for a bounded time and discard expired entries on use."""

    def __init__(
        self, *, entries: int = 32, byte_limit: int = 64 * 1024 * 1024
    ) -> None:
        self._entries = entries
        self._byte_limit = byte_limit
        self._bytes = 0
        self._cache: OrderedDict[Hashable, tuple[float, ProfileMedia]] = OrderedDict()

    def get(self, key: Hashable) -> ProfileMedia | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        deadline, media = entry
        if monotonic() >= deadline:
            self._remove(key)
            return None
        self._cache.move_to_end(key)
        return media

    def put(self, key: Hashable, media: ProfileMedia, *, ttl: float = 300) -> None:
        size = len(media.data) + len(media.still_png)
        if size > self._byte_limit:
            return
        if key in self._cache:
            self._remove(key)
        self._cache[key] = (monotonic() + ttl, media)
        self._bytes += size
        while len(self._cache) > self._entries or self._bytes > self._byte_limit:
            self._remove(next(iter(self._cache)))

    def _remove(self, key: Hashable) -> None:
        _, media = self._cache.pop(key)
        self._bytes -= len(media.data) + len(media.still_png)

    def clear(self) -> None:
        self._cache.clear()
        self._bytes = 0


def encode_webp(prepared: PreparedCard) -> bytes:
    """Encode four seconds of lossless WebP at 20 FPS."""
    fps, method = 20, 1
    count = fps * 4
    if prepared.design.width * prepared.design.height * count > 42_000_000:
        raise ValueError("Animation exceeds the 42-megapixel frame buffer budget")
    if not features.check("webp"):
        raise RuntimeError("This Pillow/libwebp build cannot encode animations")
    with ExitStack() as resources:
        frames: list[Image.Image] = []
        for index in range(count):
            frame = prepared.frame(index / count)
            resources.callback(frame.close)
            frames.append(frame)
        output = BytesIO()
        frames[0].save(
            output,
            "WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=1000 // fps,
            loop=0,
            lossless=True,
            quality=75,
            method=method,
            allow_mixed=False,
            minimize_size=False,
            kmax=0,  # Sequential playback needs no keyframes for random access.
        )
        return output.getvalue()


class ProfileMediaRenderer:
    """Own one native execution lane and its completed render cache."""

    def __init__(self, *, svg: SvgProfileRenderer | None = None) -> None:
        self.svg = svg
        self.details: DetailCardRenderer | None = None
        self._raster: NativeRasterizer | None = None
        self._lane = asyncio.Lock()
        self._tasks: set[asyncio.Task[ProfileMedia]] = set()
        self._cache = _MediaCache()
        self._revision = ""
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None
        self._start_task: asyncio.Task[str] | None = None

    def _main_media(
        self, profile: VoiceProfile, identity: CardIdentity
    ) -> ProfileMedia:
        animated = profile.appearance.tier in ANIMATED_TIERS
        key = (
            self._revision,
            "webp" if animated else "png",
            identity.language,
            catalog("voice", identity.language).revision,
            tuple(profile_labels(profile, identity).items()),
            profile.progress_ratio,
            profile.appearance,
            _image_digest(identity.avatar_bytes),
            _image_digest(identity.guild_icon_png),
        )
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        media = self._render_sync(profile, identity)
        if animated and media.extension == "png":
            self._cache.put(key, media, ttl=_DEGRADED_TTL)
        else:
            self._cache.put(key, media)
        return media

    def _detail_png(self, inputs: Hashable, draw: Callable[[], bytes]) -> bytes:
        key = (self._revision, "detail-png", inputs)
        cached = self._cache.get(key)
        if cached is not None:
            return cached.data
        data = draw()
        self._cache.put(key, ProfileMedia(data, "png"))
        return data

    def _render_sync(
        self, profile: VoiceProfile, identity: CardIdentity
    ) -> ProfileMedia:
        started = perf_counter()
        if self.svg is None:
            raise RuntimeError("Profile renderer is unavailable")
        animated = profile.appearance.tier in ANIMATED_TIERS
        prepared = self.svg.prepare(
            profile, identity, avatar_mode="animated" if animated else "static"
        )
        png = prepared.png()
        if not animated:
            return ProfileMedia(png, "png")
        try:
            data = encode_webp(prepared)
            if len(data) > MEDIA_BYTE_LIMIT:
                raise ValueError("WebP exceeds media budget")
            logger.info(
                "Profile rendered: tier=%s prepare=%.3fs total=%.3fs bytes=%d",
                profile.appearance.tier,
                prepared.prepare_seconds,
                perf_counter() - started,
                len(data),
            )
            return ProfileMedia(data, "webp", png)
        except (OSError, ValueError, RuntimeError):
            logger.warning("Voice profile WebP unavailable; returning prepared PNG")
            logger.debug("WebP failure", exc_info=True)
            return ProfileMedia(png, "png")

    def start(self) -> str:
        """Initialize native resources in a worker thread during Cog load."""
        if self._closed:
            raise RuntimeError("Profile renderer is closed")
        if self.svg is None:
            self._raster = NativeRasterizer()
            self.svg = SvgProfileRenderer(raster=self._raster)
        try:
            self.svg.raster.start()
            self.details = DetailCardRenderer(self.svg.raster, reuse=self._detail_png)
            self._revision = self.svg.source_revision()
            return self._revision
        except Exception:
            self.svg.close()
            if self._raster is not None:
                self._raster.close()
            raise

    async def astart(self) -> str:
        """Own initialization until completion even if Cog loading is cancelled."""
        if self._closed:
            raise RuntimeError("Profile renderer is closed")
        if self._start_task is None:
            self._start_task = asyncio.create_task(run_in_thread(self.start))
        return await asyncio.shield(self._start_task)

    async def render(
        self, profile: VoiceProfile, identity: CardIdentity
    ) -> ProfileMedia:
        return await self._run(lambda: self._main_media(profile, identity))

    async def render_activity(
        self, detail: ActivityDetail, identity: DetailIdentity
    ) -> ProfileMedia:
        """Render one static activity PNG through the shared worker."""
        if self.details is None:
            raise RuntimeError("Detail renderer is unavailable")
        renderer = self.details
        return await self._run(
            lambda: ProfileMedia(renderer.render_activity(detail, identity), "png")
        )

    async def render_people(
        self, detail: PeoplePresentation, identity: DetailIdentity
    ) -> ProfileMedia:
        """Render one static people PNG through the shared worker."""
        if self.details is None:
            raise RuntimeError("Detail renderer is unavailable")
        renderer = self.details
        return await self._run(
            lambda: ProfileMedia(renderer.render_people(detail, identity), "png")
        )

    async def render_xp(
        self, detail: XpDetail, identity: DetailIdentity
    ) -> ProfileMedia:
        """Render one static XP PNG, without invoking the WebP encoder."""
        if self.details is None:
            raise RuntimeError("Detail renderer is unavailable")
        renderer = self.details
        return await self._run(
            lambda: ProfileMedia(renderer.render_xp(detail, identity), "png")
        )

    async def _run(self, render: Callable[[], ProfileMedia]) -> ProfileMedia:
        if self._closed:
            raise RuntimeError("Profile renderer is closed")

        async def work() -> ProfileMedia:
            async with self._lane:
                return await run_in_thread(render)

        task = asyncio.create_task(work(), name="voice-profile-render")
        self._tasks.add(task)

        def completed(done: asyncio.Task[ProfileMedia]) -> None:
            self._tasks.discard(done)
            if not done.cancelled():
                done.exception()  # consume errors even if the original waiter left

        task.add_done_callback(completed)
        return await asyncio.shield(task)

    async def aclose(self) -> None:
        """Settle owned jobs and close the native shell, even if a waiter leaves."""
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._drain())
        await asyncio.shield(self._close_task)

    async def _drain(self) -> None:
        # Join native threads before closing resources they may still use.
        if self._start_task is not None:
            await asyncio.gather(self._start_task, return_exceptions=True)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

        self._cache.clear()
        if self.svg is not None:
            await asyncio.to_thread(self.svg.close)
        if self._raster is not None:
            await asyncio.to_thread(self._raster.close)


def _image_digest(data: bytes | None) -> bytes | None:
    return sha256(data).digest() if data is not None else None
