"""Three static SVG consumers sharing the profile's native rasterizer.

Layout and text budgets belong to SVG. This module binds labels and normalizes
chart lengths within authored tracks; it never calculates voice or XP policy.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Hashable, Mapping
from fractions import Fraction
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from stupidbot.common.timezones import timezone_label
from stupidbot.features.voice.messages import WEEKDAY_ABBR, WEEKDAYS, VoiceMessages
from stupidbot.features.voice.profile.calendar import ClockSpan
from stupidbot.features.voice.profile.details import (
    ActivityDetail,
    DetailPeriod,
    XpDetail,
)
from stupidbot.features.voice.profile.presentation import (
    DetailIdentity,
    PeoplePresentation,
)
from stupidbot.features.voice.profile.rendering.design import (
    ASSETS,
    XLINK,
    apply_tokens,
    bind_emblem,
    check_template,
    document_bytes,
    fit_texts,
    normalized_png,
    property_value,
    replace_text,
    safe_label,
    style,
    theme_tokens,
)
from stupidbot.features.voice.profile.rendering.raster import NativeRasterizer
from stupidbot.i18n.catalog import catalog
from stupidbot.i18n.policy import Language

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element


class DetailCardRenderer:
    """Borrow one native resource; the media owner schedules work and closes it."""

    def __init__(
        self,
        raster: NativeRasterizer,
        assets: Path = ASSETS / "details",
        *,
        reuse: Callable[[Hashable, Callable[[], bytes]], bytes] | None = None,
    ) -> None:
        self.raster = raster
        self.assets = assets
        self._reuse = reuse

    def _document(
        self,
        name: Literal["activity", "people", "xp"],
        identity: DetailIdentity,
        period: DetailPeriod,
    ) -> tuple[Element, dict[str, Element]]:
        root, nodes = check_template(
            (self.assets / f"{name}.svg").read_bytes(),
            frozenset(
                {
                    "card-shell",
                    "display-name",
                    "guild-name",
                    "tier-name",
                    "emblem-art",
                    "user-avatar",
                    "avatar-fallback",
                    "period-label",
                    "coverage-label",
                }
            ),
        )
        if (root.get("width"), root.get("height"), root.get("viewBox")) != (
            "960",
            "480",
            "0 0 960 480",
        ):
            raise ValueError("Detail cards require a 960 by 480 canvas")
        tokens = theme_tokens(ASSETS / "themes.json", identity.appearance)
        apply_tokens(root, tokens)
        bind_emblem(nodes, identity.appearance, tokens)
        messages = VoiceMessages(catalog("voice", identity.card.language))
        _labels(nodes, messages.labels(name))
        _labels(
            nodes,
            {
                "display-name": safe_label(identity.card.display_name),
                "guild-name": safe_label(identity.card.guild_name),
                "tier-name": messages.tier(identity.appearance.tier),
                "period-label": (
                    f"{messages.date_label(period.first_date, year=False)} – "
                    f"{messages.date_label(period.last_date, year=False)}"
                    f" · {timezone_label(period.timezone_label)}"
                ),
                "coverage-label": messages.coverage(
                    percentage=_coverage(period),
                    scope="period" if name == "activity" else "recent",
                ),
            },
        )
        try:
            avatar = normalized_png(identity.card.avatar_bytes, size=64)
        except ValueError:
            avatar = None
        if avatar:
            nodes["user-avatar"].set(
                f"{{{XLINK}}}href",
                f"data:image/png;base64,{base64.b64encode(avatar).decode()}",
            )
            style(nodes["avatar-fallback"], "display", "none")
        else:
            style(nodes["user-avatar"], "display", "none")
        return root, nodes

    def _png(
        self,
        root: Element,
        nodes: dict[str, Element],
        language: Language,
        *,
        weekday_labels: tuple[str, ...] = (),
    ) -> bytes:
        def draw() -> bytes:
            if weekday_labels:
                self._bind_weekdays(root, nodes["stat-3"], weekday_labels)
            return self._rasterize(root, nodes)

        if self._reuse is None:
            return draw()
        key = (
            language,
            catalog("voice", language).revision,
            sha256(document_bytes(root)).digest(),
            weekday_labels,
        )
        return self._reuse(key, draw)

    def _rasterize(self, root: Element, nodes: dict[str, Element]) -> bytes:
        fit_texts(root, nodes, self.raster)
        (image,) = self.raster.layers((document_bytes(root),))
        with image:
            if image.size != (960, 480):
                raise RuntimeError("Rasterizer changed the detail canvas")
            output = BytesIO()
            image.save(output, "PNG", compress_level=3)
            return output.getvalue()

    def render_activity(
        self, detail: ActivityDetail, identity: DetailIdentity
    ) -> bytes:
        """Render local clock spans separately from observation gaps and future."""
        root, nodes = self._document("activity", identity, detail.period)
        messages = VoiceMessages(catalog("voice", identity.card.language))
        presence = detail.presence
        if detail.period.observed_seconds or presence.total_seconds:
            values = (
                messages.duration(presence.total_seconds, compact=True),
                messages.duration(presence.group_seconds, compact=True),
                messages.duration(presence.solo_seconds, compact=True),
                f"{presence.session_count:,}",
            )
        else:
            values = ("-",) * 4
        stats = (
            messages.duration(presence.average_session_seconds, compact=True)
            if presence.session_count
            else "-",
            messages.duration(presence.median_session_seconds, compact=True)
            if presence.session_count
            else "-",
            _hour_label(detail.peak_hours, messages),
        )
        _labels(nodes, {f"metric-{i}": value for i, value in enumerate(values)})
        _labels(nodes, {f"stat-{i}": value for i, value in enumerate(stats)})
        _activity_chart(nodes, detail, messages)
        return self._png(
            root,
            nodes,
            identity.card.language,
            weekday_labels=_weekday_labels(detail.peak_weekdays, messages),
        )

    def _bind_weekdays(
        self,
        root: Element,
        node: Element,
        labels: tuple[str, ...],
    ) -> None:
        for label in labels[:-1]:
            replace_text(node, label)
            box = self.raster.query(document_bytes(root)).get(node.attrib["id"])
            if box is not None and box.width <= float(node.attrib["data-width"]):
                return
        replace_text(node, labels[-1])

    def render_people(
        self, presentation: PeoplePresentation, identity: DetailIdentity
    ) -> bytes:
        """Render aligned shared and one-on-one durations, without avatars."""
        detail = presentation.detail
        root, nodes = self._document("people", identity, detail.period)
        messages = VoiceMessages(catalog("voice", identity.card.language))
        if detail.companions:
            style(nodes["empty-people"], "display", "none")
        for i in range(5):
            _person_row(nodes, presentation, i, messages)
        if detail.presence.total_seconds or (
            detail.lifetime_period and detail.lifetime_period.observed_seconds
        ):
            summary = (
                f"{detail.unique_people:,}",
                messages.duration(detail.presence.group_seconds, compact=True),
                messages.duration(detail.private_seconds, compact=True),
                messages.duration(detail.bots.any_bot_seconds, compact=True),
            )
        else:
            summary = ("-",) * 4
        _labels(nodes, {f"summary-{i}": value for i, value in enumerate(summary)})
        top = min(
            detail.bots.by_bot, key=lambda item: (-item[1], item[0]), default=None
        )
        top_name, top_time = "-", ""
        if top is not None:
            top_name = safe_label(
                presentation.names.get(
                    top[0],
                    messages.catalog.pgettext("unknown_user", "Unknown user"),
                )
            )
            top_time = messages.duration(top[1], compact=True)
        _labels(
            nodes,
            {
                "top-bot-name": top_name,
                "top-bot-time": top_time,
            },
        )
        recent_voice = messages.duration(
            detail.recent_presence.group_seconds, compact=True
        )
        replace_text(
            nodes["recent-summary"],
            messages.recent_people(
                duration=recent_voice, count=detail.recent_unique_people
            )
            if detail.period.observed_seconds or detail.recent_presence.total_seconds
            else messages.catalog.pgettext("no_observations", "No observations"),
        )
        _lifetime_labels(nodes, detail.lifetime_period, messages)
        return self._png(root, nodes, identity.card.language)

    def render_xp(self, detail: XpDetail, identity: DetailIdentity) -> bytes:
        """Format exact policy components only at the presentation boundary."""
        root, nodes = self._document("xp", identity, detail.period)
        messages = VoiceMessages(catalog("voice", identity.card.language))
        xp = detail.breakdown
        total = xp.total
        positive = {
            "solo": xp.solo_base,
            "social": xp.social_base,
            "group": xp.large_group_bonus,
            "stream": xp.stream_bonus,
            "video": xp.video_bonus,
        }
        negative = {
            "mute": xp.mute_reduction,
            "deaf": xp.deaf_reduction,
            "cap": xp.bonus_cap_reduction,
        }
        muted = property_value(nodes["xp-label-solo"], "fill", "")
        for key, value in positive.items():
            _bind_xp(nodes[f"xp-{key}"], value, muted)
        for key, value in negative.items():
            _bind_xp(nodes[f"xp-{key}"], value, muted, negative=True)
        _bind_xp(nodes["recent-xp"], detail.recent_xp, muted, suffix=" XP")
        _labels(
            nodes,
            {
                "xp-total": f"{int(total):,} XP",
                "xp-estimate": messages.remaining_voice(
                    None if detail.estimate is None else detail.estimate.expected_hours
                ),
            },
        )
        if not total and not (
            detail.lifetime_period and detail.lifetime_period.observed_seconds
        ):
            for key in (*positive, *negative):
                replace_text(nodes[f"xp-{key}"], "-")
            replace_text(nodes["xp-total"], "-")
        if not detail.period.observed_seconds and not detail.recent_xp:
            replace_text(nodes["recent-xp"], "-")
        _lifetime_labels(nodes, detail.lifetime_period, messages)
        return self._png(root, nodes, identity.card.language)


def _hour_label(hours: tuple[int, ...], messages: VoiceMessages) -> str:
    if not hours:
        return "-"
    if len(hours) == 24:
        return messages.catalog.pgettext("all_day", "All day")
    ranges: list[tuple[int, int]] = []
    for hour in hours:
        if ranges and ranges[-1][1] == hour:
            ranges[-1] = (ranges[-1][0], hour + 1)
        else:
            ranges.append((hour, hour + 1))
    if len(ranges) == 1:
        start, end = ranges[0]
        return f"{start:02}:00-{end:02}:00"
    if len(ranges) == 2:
        return ", ".join(f"{start:02}-{end:02}" for start, end in ranges)
    return messages.catalog.pgettext("multiple_peaks", "Multiple peaks")


def _weekday_labels(days: tuple[int, ...], messages: VoiceMessages) -> tuple[str, ...]:
    if not days:
        return ("-",)
    if len(days) == 7:
        return (messages.catalog.pgettext("all_days", "All days"),)
    names = tuple(messages.catalog.pgettext("weekday", WEEKDAYS[day]) for day in days)
    if len(days) == 1:
        return names
    abbreviations = tuple(
        messages.catalog.pgettext("weekday_short", WEEKDAY_ABBR[day]) for day in days
    )
    labels = [", ".join(names)]
    if len(days) >= 3 and days[-1] - days[0] + 1 == len(days):
        labels.extend(
            (
                f"{names[0]}-{names[-1]}",
                f"{abbreviations[0]}-{abbreviations[-1]}",
            )
        )
    else:
        labels.append(", ".join(abbreviations))
        if len(days) >= 4:
            labels.append(" ".join(abbreviation[:2] for abbreviation in abbreviations))
    return tuple(labels)


def _bind_xp(
    node: Element,
    value: Fraction,
    muted: str,
    *,
    negative: bool = False,
    suffix: str = "",
) -> None:
    label = _xp(value)
    if value >= 1:
        label = ("−" if negative else "+") + label
    replace_text(node, label + suffix)
    if value == 0:
        style(node, "fill", muted)


def _xp(value: Fraction) -> str:
    if 0 < value < 1:
        return "<1"
    whole = int(value)
    for scale, suffix in ((10**12, "T"), (10**9, "B"), (10**6, "M")):
        if whole >= max(scale, 10**7):
            tenths = whole * 10 // scale
            return f"{tenths // 10}.{tenths % 10}{suffix}"
    return f"{whole:,}"


def _coverage(period: DetailPeriod) -> str:
    possible = (period.time_range.end - period.time_range.start).total_seconds()
    hundredths = (
        Fraction(str(period.observed_seconds)) * 10_000 // Fraction(str(possible))
    )
    return f"{hundredths // 100}.{hundredths % 100:02}%"


def _lifetime_labels(
    nodes: dict[str, Element], period: DetailPeriod | None, messages: VoiceMessages
) -> None:
    _labels(
        nodes,
        {
            "lifetime-label": messages.history(period.first_date if period else None),
            "lifetime-coverage": messages.coverage(
                percentage=_coverage(period) if period else "—", scope="lifetime"
            ),
        },
    )


def _labels(nodes: dict[str, Element], values: Mapping[str, str]) -> None:
    for key, value in values.items():
        replace_text(nodes[key], value)


def _activity_chart(
    nodes: dict[str, Element], detail: ActivityDetail, messages: VoiceMessages
) -> None:
    if not any(day.clock_change_spans for day in detail.days):
        style(nodes["clock-note"], "display", "none")
    for i, day in enumerate(detail.days):
        prefix = f"day-{i}"
        track = nodes[f"{prefix}-track"]
        spans = {
            "future": day.future_spans,
            "missing": day.missing_spans,
            "voice": day.voice_spans,
            "clock": day.clock_change_spans,
        }
        for name, intervals in spans.items():
            path = nodes[f"{prefix}-{name}"]
            path.set(
                "d",
                _span_path(track, intervals, float(path.get("data-min-height", "0"))),
            )
        if not day.clock_change_spans:
            style(nodes[f"{prefix}-dst"], "display", "none")
        label = nodes.get(f"date-{i}")
        if label is not None:
            replace_text(
                label,
                messages.catalog.pgettext("today", "Today")
                if i == 29
                else f"{day.date:%d}",
            )


def _span_path(track: Element, spans: tuple[ClockSpan, ...], minimum: float) -> str:
    """Union display footprints within one authored column; never add opacity."""
    height = float(track.attrib["height"])
    x, y = float(track.attrib["x"]), float(track.attrib["y"])
    width = float(track.attrib["width"])
    bands: list[tuple[float, float]] = []
    for span in spans:
        start, end = (
            minute / 1440 * height for minute in (span.start_minute, span.end_minute)
        )
        length = min(height, max(end - start, minimum))
        top = min(height - length, max(0, (start + end - length) / 2))
        bottom = top + length
        if bands and top <= bands[-1][1]:
            top, previous_end = bands.pop()
            bottom = max(bottom, previous_end)
        bands.append((top, bottom))
    return " ".join(
        f"M{x:g} {y + top:g}h{width:g}v{bottom - top:g}h{-width:g}Z"
        for top, bottom in bands
    )


def _person_row(
    nodes: dict[str, Element],
    presentation: PeoplePresentation,
    index: int,
    messages: VoiceMessages,
) -> None:
    prefix = f"person-{index}"
    people = presentation.detail.companions
    if index >= len(people):
        style(nodes[f"{prefix}-placement"], "display", "none")
        return
    person = people[index]
    name = safe_label(
        presentation.names.get(
            person.user_id,
            messages.catalog.pgettext("unknown_user", "Unknown user"),
        )
    )
    _labels(
        nodes,
        {
            f"{prefix}-name": f"{index + 1}. {name}",
            f"{prefix}-shared": messages.duration(person.shared_seconds, compact=True),
            f"{prefix}-private": messages.duration(
                person.private_seconds, compact=True
            ),
        },
    )
    color = presentation.colors.get(person.user_id)
    if color:
        style(nodes[f"{prefix}-name"], "fill", f"#{color:06x}")
