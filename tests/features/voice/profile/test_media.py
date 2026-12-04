"""Delivery policy and owned renderer lifecycle, without native tools."""

import asyncio
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from unittest.mock import MagicMock, patch

from PIL import Image

from stupidbot.features.voice.profile import media as media_module
from stupidbot.features.voice.profile.appearance import LevelAppearancePolicy
from stupidbot.features.voice.profile.build import build_profile
from stupidbot.features.voice.profile.details import XpDetail, build_xp_detail
from stupidbot.features.voice.profile.media import (
    ProfileMedia,
    ProfileMediaRenderer,
    encode_webp,
)
from stupidbot.features.voice.profile.model import VoiceProfile
from stupidbot.features.voice.profile.presentation import CardIdentity, DetailIdentity
from stupidbot.features.voice.profile.rendering.avatar import load_avatar
from stupidbot.features.voice.profile.rendering.design import normalized_png
from stupidbot.features.voice.profile.rendering.detail_renderer import (
    DetailCardRenderer,
)
from stupidbot.features.voice.profile.rendering.raster import Box
from stupidbot.features.voice.profile.rendering.svg_renderer import (
    PreparedCard,
    SvgProfileRenderer,
)
from stupidbot.features.voice.timeline import VoiceTimeline
from stupidbot.i18n.policy import Language


def profile_at(level: int = 1) -> VoiceProfile:
    profile = build_profile(
        VoiceTimeline((), (), ()),
        10,
        42,
        "UTC",
    )
    return replace(
        profile, level=level, appearance=LevelAppearancePolicy().for_level(level)
    )


class TestMedia(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_detail_waiter_keeps_worker_owned_until_shutdown(
        self,
    ) -> None:
        svg = MagicMock(spec=SvgProfileRenderer)
        details = MagicMock(spec=DetailCardRenderer)
        started, release = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()
        renderer = ProfileMediaRenderer(svg=svg)
        renderer.details = details
        detail = build_xp_detail(
            VoiceTimeline((), (), ()), 1, 1, datetime(2026, 10, 3, tzinfo=UTC)
        )
        identity = DetailIdentity(
            CardIdentity("N", "G", language=Language.EN), profile_at().appearance
        )

        def render(_detail: XpDetail, _identity: DetailIdentity) -> bytes:
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("Test did not release detail worker")
            return b"png"

        details.render_xp.side_effect = render
        waiter = asyncio.create_task(renderer.render_xp(detail, identity))
        await started.wait()
        try:
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            waiting = asyncio.Event()

            async def render_main() -> ProfileMedia:
                waiting.set()
                return await renderer.render(profile_at(), identity.card)

            with patch.object(
                renderer, "_render_sync", return_value=ProfileMedia(b"main", "png")
            ) as main:
                next_render = asyncio.create_task(render_main())
                await waiting.wait()
                main.assert_not_called()
                svg.close.assert_not_called()
                release.set()
                self.assertEqual(await next_render, ProfileMedia(b"main", "png"))
        finally:
            release.set()
            await renderer.aclose()
        svg.close.assert_called_once()

    async def test_tier_policy_and_prepared_png_fallback(self) -> None:
        svg = MagicMock(spec=SvgProfileRenderer)
        prepared = MagicMock(spec=PreparedCard)
        prepared.png.return_value = b"png"
        prepared.prepare_seconds = 0.1
        svg.prepare.return_value = prepared
        renderer = ProfileMediaRenderer(svg=svg)
        identity = CardIdentity("Name", "Guild", language=Language.EN)
        with patch.object(media_module, "encode_webp", return_value=b"webp") as encode:
            for level in (1, 5, 10):
                self.assertEqual(
                    (await renderer.render(profile_at(level), identity)).extension,
                    "png",
                )
            svg.prepare.assert_called_with(
                profile_at(10), identity, avatar_mode="static"
            )
            encode.assert_not_called()
            for level in (20, 35, 50, 75, 100):
                result = await renderer.render(profile_at(level), identity)
                self.assertEqual(result, ProfileMedia(b"webp", "webp", b"png"))
        svg.prepare.assert_called_with(
            profile_at(100), identity, avatar_mode="animated"
        )
        svg.prepare.reset_mock()
        fallback = replace(profile_at(20), total_xp=1)
        with (
            patch.object(media_module, "monotonic", return_value=100) as clock,
            patch.object(
                media_module, "encode_webp", side_effect=[OSError("encoder"), b"webp"]
            ) as encode,
        ):
            with self.assertLogs(media_module.logger, level="WARNING"):
                result = await renderer.render(fallback, identity)
            self.assertEqual(result, ProfileMedia(b"png", "png"))
            clock.return_value = 110
            self.assertIs(await renderer.render(fallback, identity), result)
            encode.assert_called_once()
            clock.return_value = 116
            self.assertEqual(
                await renderer.render(fallback, identity),
                ProfileMedia(b"webp", "webp", b"png"),
            )
        self.assertEqual(svg.prepare.call_count, 2)
        await renderer.aclose()
        await renderer.aclose()
        svg.close.assert_called_once()

    async def test_main_cache_separates_visible_inputs_assets_and_language(
        self,
    ) -> None:
        renderer = ProfileMediaRenderer()
        self.addAsyncCleanup(renderer.aclose)
        profile = replace(profile_at(), total_voice_seconds=61)
        identity = CardIdentity(
            "Listener", "Guild", b"avatar", b"icon", language=Language.EN
        )
        with patch.object(
            renderer,
            "_render_sync",
            side_effect=[ProfileMedia(str(i).encode(), "png") for i in range(8)],
        ) as render:
            original = await renderer.render(profile, identity)
            equivalent = replace(profile, total_voice_seconds=62, guild_id=77)
            self.assertIs(await renderer.render(equivalent, identity), original)
            render.assert_called_once()
            for changed in (
                replace(identity, avatar_bytes=b"other avatar"),
                replace(identity, guild_icon_png=b"other icon"),
                replace(identity, language=Language.RU),
            ):
                self.assertNotEqual(await renderer.render(profile, changed), original)
            for changed_profile in (
                replace(profile, total_voice_seconds=120),
                replace(profile, progress_ratio=0.01),
                replace(profile, timezone_label="Europe/Moscow"),
            ):
                self.assertNotEqual(
                    await renderer.render(changed_profile, identity), original
                )
        self.assertEqual(render.call_count, 7)

    async def test_detail_reuses_visible_svg_across_exact_as_of_changes(self) -> None:
        renderer = ProfileMediaRenderer()
        self.addAsyncCleanup(renderer.aclose)
        raster = MagicMock()
        details = DetailCardRenderer(raster, reuse=renderer._detail_png)
        renderer.details = details
        card = CardIdentity("Listener", "Guild", language=Language.EN)
        identity = DetailIdentity(card, profile_at().appearance)
        timeline = VoiceTimeline((), (), ())
        noon = datetime(2026, 10, 3, 12, tzinfo=UTC)
        with patch.object(
            details, "_rasterize", side_effect=[b"first", b"next date", b"localized"]
        ) as rasterize:
            first = await renderer.render_xp(
                build_xp_detail(timeline, 1, 1, noon), identity
            )
            equivalent = await renderer.render_xp(
                build_xp_detail(timeline, 1, 1, noon + timedelta(seconds=1)), identity
            )
            self.assertEqual(equivalent, first)
            rasterize.assert_called_once()
            next_date = await renderer.render_xp(
                build_xp_detail(timeline, 1, 1, noon + timedelta(days=1)), identity
            )
            localized = await renderer.render_xp(
                build_xp_detail(timeline, 1, 1, noon),
                replace(identity, card=replace(card, language=Language.RU)),
            )
        self.assertEqual(next_date.data, b"next date")
        self.assertEqual(localized.data, b"localized")

    async def test_prepare_failure_allows_same_inputs_to_retry(self) -> None:
        svg = MagicMock(spec=SvgProfileRenderer)
        svg.prepare.side_effect = RuntimeError("native unavailable")
        renderer = ProfileMediaRenderer(svg=svg)
        self.addAsyncCleanup(renderer.aclose)
        profile = profile_at(20)
        identity = CardIdentity("N", "G", language=Language.EN)
        with patch.object(media_module, "encode_webp", return_value=b"webp") as encode:
            with self.assertRaises(RuntimeError):
                await renderer.render(profile, identity)
            encode.assert_not_called()
            svg.prepare.side_effect = None
            svg.prepare.return_value.png.return_value = b"png"
            svg.prepare.return_value.prepare_seconds = 0.1
            self.assertEqual(
                await renderer.render(profile, identity),
                ProfileMedia(b"webp", "webp", b"png"),
            )

    async def test_close_waits_for_native_worker_after_cancelled_waiter(self) -> None:
        svg = MagicMock(spec=SvgProfileRenderer)
        started = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        renderer = ProfileMediaRenderer(svg=svg)

        def render(_profile: VoiceProfile, _identity: CardIdentity) -> ProfileMedia:
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("Test did not release worker")
            return ProfileMedia(b"png", "png")

        with patch.object(renderer, "_render_sync", side_effect=render):
            waiter = asyncio.create_task(
                renderer.render(
                    profile_at(), CardIdentity("N", "G", language=Language.EN)
                )
            )
            await started.wait()
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            svg.close.assert_not_called()
            release.set()
            await renderer.aclose()
        svg.close.assert_called_once()


class TestMediaBytes(unittest.TestCase):
    def test_attachment_limit_uses_existing_still(self) -> None:
        media = ProfileMedia(b"animated", "webp", b"png")
        self.assertIs(media.within(8), media)
        self.assertEqual(media.within(3), ProfileMedia(b"png", "png"))
        with self.assertRaises(ValueError):
            media.within(2)

    def test_encoder_keeps_eighty_frames_four_seconds_and_lossless_options(
        self,
    ) -> None:
        prepared = MagicMock(spec=PreparedCard)
        prepared.design.width, prepared.design.height = 960, 480
        frame = MagicMock(spec=Image.Image)
        prepared.frame.return_value = frame
        encode_webp(prepared)
        self.assertEqual(prepared.frame.call_count, 80)
        self.assertEqual(prepared.frame.call_args.args, (79 / 80,))
        options = frame.save.call_args.kwargs
        self.assertEqual(options["duration"], 50)
        self.assertTrue(options["lossless"])
        self.assertEqual(options["kmax"], 0)
        self.assertEqual(options["method"], 1)

    def test_webp_closes_frames_after_success_or_encoding_failure(self) -> None:
        for fail in (False, True):
            with self.subTest(fail=fail):
                prepared = MagicMock(spec=PreparedCard)
                prepared.design.width, prepared.design.height = 2, 2
                frames = [Image.new("RGBA", (2, 2), "red") for _ in range(80)]
                for frame in frames:
                    self.addCleanup(frame.close)
                prepared.frame.side_effect = frames
                if fail:
                    with patch.object(
                        Image.Image, "save", side_effect=OSError("encode")
                    ):
                        with self.assertRaisesRegex(OSError, "encode"):
                            encode_webp(prepared)
                else:
                    data = encode_webp(prepared)
                    with Image.open(BytesIO(data)) as result:
                        self.assertEqual(
                            result.convert("RGBA").getpixel((0, 0)), (255, 0, 0, 255)
                        )
                for frame in frames:
                    with self.assertRaises(ValueError):
                        frame.getpixel((0, 0))

    def test_webp_closes_partial_frames_when_composition_fails(self) -> None:
        prepared = MagicMock(spec=PreparedCard)
        prepared.design.width, prepared.design.height = 2, 2
        frame = Image.new("RGBA", (2, 2), "red")
        self.addCleanup(frame.close)
        prepared.frame.side_effect = [frame, RuntimeError("composition")]
        with self.assertRaisesRegex(RuntimeError, "composition"):
            encode_webp(prepared)
        with self.assertRaises(ValueError):
            frame.getpixel((0, 0))

    def test_png_closes_temporary_frame_after_success_or_encoding_failure(self) -> None:
        for fail in (False, True):
            with self.subTest(fail=fail):
                prepared = MagicMock(spec=PreparedCard)
                frame = Image.new("RGBA", (2, 2), "blue")
                self.addCleanup(frame.close)
                prepared.frame.return_value = frame
                if fail:
                    with patch.object(
                        Image.Image, "save", side_effect=OSError("encode")
                    ):
                        with self.assertRaisesRegex(OSError, "encode"):
                            PreparedCard.png(prepared)
                else:
                    data = PreparedCard.png(prepared)
                    with Image.open(BytesIO(data)) as result:
                        self.assertEqual(result.getpixel((0, 0)), (0, 0, 255, 255))
                with self.assertRaises(ValueError):
                    frame.getpixel((0, 0))

    def test_animated_avatar_decoder_and_corruption_limits(self) -> None:
        output = BytesIO()
        first = Image.new("RGBA", (16, 16), "red")
        second = Image.new("RGBA", (16, 16), "blue")
        first.save(
            output, "GIF", save_all=True, append_images=[second], duration=100, loop=0
        )
        avatar = load_avatar(output.getvalue(), Box(0, 0, 16, 16))
        self.assertIsNotNone(avatar)
        if avatar is None:
            self.fail("GIF was not decoded")
        self.assertEqual(len(avatar.frames), 2)
        self.assertNotEqual(avatar.at(0).tobytes(), avatar.at(0.025).tobytes())
        with self.assertRaises(ValueError):
            load_avatar(b"bad", Box(0, 0, 16, 16))
        with self.assertRaises(ValueError):
            normalized_png(b"x" * (4 * 1024 * 1024 + 1))
