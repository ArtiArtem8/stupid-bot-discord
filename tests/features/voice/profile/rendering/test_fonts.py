"""Keep translated voice labels renderable without host-specific fonts."""

from unittest import TestCase

from babel.messages.pofile import read_po
from PIL import Image, ImageDraw, ImageFont

from stupidbot.i18n.catalog import ROOT
from stupidbot.i18n.policy import Language

_BUNDLED_FONTS = ("Inter.ttf", "NotoSansKR-UI.ttf")
_MISSING_GLYPH = "\U0010ffff"


def _font(name: str) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(ROOT / "assets/fonts" / name), 24)


def _render_glyph(font: ImageFont.FreeTypeFont, character: str) -> bytes:
    with Image.new("L", (48, 48)) as image:
        ImageDraw.Draw(image).text((0, 0), character, font=font, fill=255)
        return image.tobytes()


def _translated_texts(language: Language) -> list[str]:
    """Collect every translated form, including all plural forms."""
    path = ROOT / "features" / "voice" / "locales" / f"{language}.po"
    with path.open("rb") as file:
        messages = read_po(file)
    texts: list[str] = []
    for message in messages:
        if not message.id:
            continue
        value = message.string
        if isinstance(value, str):
            texts.append(value)
        elif value:
            texts.extend(part for part in value if part)
    return texts


class ProfileFontTests(TestCase):
    def test_bundled_korean_font_contains_every_translated_hangul_glyph(self) -> None:
        font = _font("NotoSansKR-UI.ttf")
        missing_glyph = _render_glyph(font, _MISSING_GLYPH)
        glyphs: set[str] = set()
        for text in _translated_texts(Language.KO):
            glyphs.update(character for character in text if "가" <= character <= "힣")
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
            glyphs: set[str] = set()
            for text in _translated_texts(language):
                glyphs.update(
                    character for character in text if not character.isspace()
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
