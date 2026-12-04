"""Read-only references for transcripts; never permissions to execute a command."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re

from .smart_commands import _money
from .ui_commands import _ORDINALS


_ORDER = r"заказ(?:а|у|ом|е|ы|ов)?"
_ID = re.compile(rf"\b{_ORDER}\s*(?:(?:номер|номером|№)\s*)?([0-9]{{1,18}})(?![0-9])\b", re.I)
_UNIT = re.compile(r"\s*(?:[.,]\s*\d|-?(?:й|ый|ой|ий|му|ому|го|ого|ую)\b|руб\w*|р\b|₽|километр\w*|км\b|минут\w*|час\w*)", re.I)
_ORDINAL = "|".join(sorted(map(re.escape, _ORDINALS), key=len, reverse=True))
_POSITION = rf"(?:{_ORDINAL}|[0-9]{{1,3}}-?(?:й|ый|ой|ий|му|ому|го|ого|ую))"
_PROFIT = r"выгодн(?:ый|ого|ому|ым|ом|ые|ых|ыми|ая|ую|ой)"
_REFERENCE = re.compile(rf"\b(?P<position>{_POSITION})\s+(?:(?P<profitable>{_PROFIT})\s+)?{_ORDER}\b", re.I)


def explicit_order_ids(text):
    """Keep textual identifiers exactly, including zeroes; exclude fare units."""
    found = []
    for match in _ID.finditer(str(text)):
        if _UNIT.match(text[match.end():]):
            continue
        identity = match[1]
        if identity not in found:
            found.append(identity)
    return found


def spoken_order_ids(text, planned_ids):
    allowed = set(planned_ids)
    return [identity for identity in explicit_order_ids(text) if identity in allowed]


def spoken_bid(text, planned_bid):
    """A complete spoken stake after its verb; fares/revenue are not stakes.

    The confirmed prefix may end before 'рублей'. It must contain the entire
    planned number: 'Ставлю 200' cannot log a planned 250 or 2000.
    """
    if planned_bid is None or isinstance(planned_bid, bool):
        return None
    try:
        planned = Decimal(str(planned_bid))
    except (ValueError, InvalidOperation):
        return None
    if not planned.is_finite() or not 0 < planned <= 100000:
        return None
    clean = " ".join(str(text).lower().replace('ё', 'е').split())
    for sentence in re.split(r'(?<=[.!?;])\s+', clean):
        match = re.fullmatch(r'(?:ставлю|ставь|предлагаю|предложи) (.+)', sentence.strip(' .!?;'))
        amount = _money(match[1]) if match else None
        if amount == planned:
            return planned_bid
    return None


def referenced_order_ids(text, known_ids, *, visible=(), selected=None, current=None, queued=None):
    """Log mentions, including ambiguous alternatives, against known UI state.

    Returning several references is for CSV attribution only. The command
    router still rejects compound or ambiguous order actions.
    """
    known = set(known_ids)
    found = [(match.start(), match[1]) for match in _ID.finditer(text)
             if match[1] in known and not _UNIT.match(text[match.end():])]
    clean = text.lower().replace('ё', 'е')
    for match in _REFERENCE.finditer(clean):
        position = match['position']
        index = _ORDINALS.get(position)
        if index is None:
            index = int(re.match(r'\d+', position)[0])
        rows = [row for row in visible if not match['profitable'] or row.get('profitable')]
        if 1 <= index <= len(rows) and rows[index-1]['order_id'] in known:
            found.append((match.start(), rows[index-1]['order_id']))
    for pattern, identity in (
        (rf'\b(?:этот|этого|этому|открытый|выбранный) { _ORDER }\b', selected),
        (r'\b(?:текущ(?:ий заказ|его заказа|ая поездка|ую поездку|ей поездке)|поездк(?:а|у|е))\b', current),
        (rf'\bследующ(?:ий|его|ему) { _ORDER }\b', queued),
    ):
        if identity in known:
            match = re.search(pattern, clean)
            if match:
                found.append((match.start(), identity))
    result = []
    for _, identity in sorted(found):
        if identity not in result:
            result.append(identity)
    return result


def reply_about_order(text):
    """Contextual replies; a generic instruction/example is not an attribution."""
    return bool(re.match(r'^(?:этот заказ\b|заказ\b|следующий заказ\b|поездка\b|из района\b|ставлю\b|ставь\b|предлагаю\b|пропускаю\b)',
                         str(text).strip().lower()))
