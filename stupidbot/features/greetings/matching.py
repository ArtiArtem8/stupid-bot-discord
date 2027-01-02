"""Recognize short, direct greetings and sign-offs in Discord chat."""

import re
from collections.abc import Iterable, Iterator

from rapidfuzz import fuzz, process

_DISCORD_NOISE = re.compile(r"<a?:[A-Za-z0-9_]+:\d+>|<@[!&]?\d+>|<#\d+>")
_QUOTED = re.compile(r'(?m)^[ \t]*>|[`«»“”"]')
_BREAK = re.compile(r"[.,!?;:\n]")
_FILLERS = frozenset(
    "всем ребята друзья снова сегодня ну все народ всех вам уже".split()
)
_INTRO = _FILLERS.union(
    "всё я мне с пока споки привет ребят ладно окей кажется пожалуй очень и тогда "
    "пойду прощаюсь".split()
)
_ADDRESS = frozenset(
    "чат чатик ребят ребзя команда брат братцы братья котики котята сосед соседи "
    "господа коллеги товарищи дорогие родные любимые солнышко мир страна банда "
    "девочки мальчики девчонки мужики парни дамы чуваки красавцы админы игроки "
    "пацаны зрители подписчики дружище подруга клан гильдия бойцы модераторы "
    "стример тиммейты братва ребятки ребятушки товарищ коллега студенты "
    "саша миша катя оля ира дима лёша андрей макс антон лена настя лиза артём анна "
    "серёжа соня сергей петя никита денис роман иван даша мария аня кирилл влад "
    "слава вера алексей юля ксюша вика максим семён стас полина даня елена "
    "александр марина виктор егор алёна лёха".split()
)


def _allows_intro(text: str) -> bool:
    words = [match.group() for match in re.finditer(r"\w+", text.casefold())]
    if _INTRO.issuperset(words):
        return True
    return bool(_BREAK.search(text)) and " ".join(words) in {
        "не могу уснуть",
        "я ушёл",
        "я ушел",
        "я спать",
        "ну что",
        "всё я спать",
    }


def _is_address_or_farewell(words: list[str]) -> bool:
    tail = [word.casefold() for word in words]
    if len(words) == 1 and (tail[0] in _ADDRESS or words[0].istitle()):
        return True
    return _FILLERS.issuperset(tail) or " ".join(tail) in {
        "пока",
        "увидимся",
        "удачи",
        "сладких снов",
        "хорошей игры",
        "я спать",
        "я ушёл",
        "я ушел",
        "до связи",
        "всем удачи",
        "удачи всем",
        "друзья мои",
        "дорогие мои",
    }


def _allows_tail(text: str, phrase: str) -> bool:
    words = [match.group() for match in re.finditer(r"\w+", text)]
    if not words:
        return "?" not in text
    if "?" not in text and _is_address_or_farewell(words):
        return True
    gap = text.partition(words[0])[0]
    # A follow-up question can be independent. Be stricter with possible deadlines.
    if phrase == "до завтра" or "?" in gap or not _BREAK.search(gap):
        return False
    tail = " ".join(words).casefold()
    return (
        "!" in gap
        or tail.startswith(("как ", "кто ", "вы ", "кстати ", "всем "))
        or tail == "я тут"
    )


def _candidates(
    text: str, words: list[re.Match[str]], size: int
) -> Iterator[tuple[str, str]]:
    for start in range(len(words) - size + 1):
        span = words[start : start + size]
        left, right = span[0].start(), span[-1].end()
        if _BREAK.search(text[left:right]) or not _allows_intro(text[:left]):
            continue
        yield " ".join(w.group().casefold() for w in span), text[right:]


def match_score(content: str, phrases: Iterable[str], threshold: int) -> float:
    """Return the best direct greeting score, or zero for unrelated messages.

    Only multiword greetings allow spelling variation. At most three extra
    words may surround the phrase, including any follow-up question.
    """
    text = _DISCORD_NOISE.sub(" ", content.replace("__", ""))
    if _QUOTED.search(text):
        return 0
    words = list(re.finditer(r"\w+", text))
    groups: dict[int, list[str]] = {}
    for phrase in phrases:
        parts = phrase.casefold().split()
        if parts and 0 <= len(words) - len(parts) <= 3:
            groups.setdefault(len(parts), []).append(" ".join(parts))

    best = 0.0
    for size, choices in groups.items():
        for candidate, tail in _candidates(text, words, size):
            phrase, score = _closest(candidate, choices, threshold)
            if score > best and _allows_tail(tail, phrase):
                best = score
    return best


def _closest(candidate: str, choices: list[str], threshold: int) -> tuple[str, float]:
    if candidate in choices:
        return candidate, 100
    # "Завтра до" starts a time range, even though it has the same two words.
    reverse = " ".join(reversed(candidate.split()))
    if reverse in choices and reverse != "до завтра":
        return reverse, 100
    if " " not in candidate:
        return "", 0
    match = process.extractOne(
        candidate, choices, scorer=fuzz.ratio, score_cutoff=threshold
    )
    return (match[0], match[1]) if match else ("", 0)
