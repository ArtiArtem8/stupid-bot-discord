"""Keep translated voice labels renderable without host-specific fonts."""

from unittest import TestCase

from PIL import Image, ImageDraw, ImageFont

from stupidbot.i18n.catalog import ROOT, catalog
from stupidbot.i18n.policy import Language

_BUNDLED_FONTS = ("Inter.ttf", "NotoSansKR-UI.ttf")
_MISSING_GLYPH = "\U0010ffff"


def _font(name: str) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(ROOT / "assets/fonts" / name), 24)


def _render_glyph(font: ImageFont.FreeTypeFont, character: str) -> bytes:
    with Image.new("L", (48, 48)) as image:
        ImageDraw.Draw(image).text((0, 0), character, font=font, fill=255)
        return image.tobytes()


class ProfileFontTests(TestCase):
    def test_bundled_korean_font_contains_every_translated_hangul_glyph(self) -> None:
        font = _font("NotoSansKR-UI.ttf")
        missing_glyph = _render_glyph(font, _MISSING_GLYPH)
        messages = catalog("voice", Language.KO)
        glyphs: set[str] = set()
        for key in messages.keys:
            context, source = key.split("\x04", 1)
            glyphs.update(
                character
                for character in messages.pgettext(context, source)
                if "가" <= character <= "힣"
            )
        self.assertGreater(len(glyphs), 0)
        for character in sorted(glyphs):
            with self.subTest(character=character):
                self.assertNotEqual(_render_glyph(font, character), missing_glyph)

    def test_bundled_fonts_cover_every_translated_voice_glyph(self) -> None:
        fonts = {name: _font(name) for name in _BUNDLED_FONTS}
        missing = {
            name: _render_glyph(font, _MISSING_GLYPH) for name, font in fonts.items()
        }
        for language in Language:
            messages = catalog("voice", language)
            glyphs: set[str] = set()
            for key in messages.keys:
                context, source = key.split("\x04", 1)
                glyphs.update(
                    character
                    for character in messages.pgettext(context, source)
                    if not character.isspace()
                )
            missing_glyphs = [
                character
                for character in sorted(glyphs)
                if not any(
                    _render_glyph(font, character) != missing[name]
                    for name, font in fonts.items()
                )
            ]
            with self.subTest(language=language.value):
                self.assertEqual(missing_glyphs, [])
