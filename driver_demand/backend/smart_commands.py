"""Small, conservative Russian grammar for replying to a visible smart offer.

No model, semantic guess or driver action is involved here. Only a complete,
unambiguous command is returned; the replay runtime still checks the offer,
driver, order availability and price immediately before applying it.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re


_UNITS = {
    "ноль": 0,
    "нуль": 0,
    "один": 1,
    "одна": 1,
    "одно": 1,
    "одну": 1,
    "два": 2,
    "две": 2,
    "три": 3,
    "четыре": 4,
    "пять": 5,
    "шесть": 6,
    "семь": 7,
    "восемь": 8,
    "девять": 9,
}
_TEENS = dict(
    zip(
        (
            "десять",
            "одиннадцать",
            "двенадцать",
            "тринадцать",
            "четырнадцать",
            "пятнадцать",
            "шестнадцать",
            "семнадцать",
            "восемнадцать",
            "девятнадцать",
        ),
        range(10, 20),
    )
)
_TENS = dict(
    zip(
        (
            "двадцать",
            "тридцать",
            "сорок",
            "пятьдесят",
            "шестьдесят",
            "семьдесят",
            "восемьдесят",
            "девяносто",
        ),
        range(20, 100, 10),
    )
)
_HUNDREDS = dict(
    zip(
        (
            "сто",
            "двести",
            "триста",
            "четыреста",
            "пятьсот",
            "шестьсот",
            "семьсот",
            "восемьсот",
            "девятьсот",
        ),
        range(100, 1000, 100),
    )
)
_ACCEPT = r"(?:бери|взять|возьми|принимай|прими|принять|берем|забери|забирай|забрать)"
_SKIP = (
    r"(?:пропусти|пропустить|пропускай|пропускаем|пропуск|отклони|отклонить|отклоняй)"
)
_BID = r"(?:ставь|поставь|поставить|предложи|предложить|предлагай|выстави|выставить)"
_OBJECT = r"(?: (?:заказ|этот заказ|его))?"
_RUBLES = r"(?:рубль|рубля|рублей|руб|р|₽)"
_KOPECKS = r"(?:копейка|копейку|копейки|копеек|коп)"
_CLARIFY = (
    "Скажите «бери», «пропусти» или «ставь» и одну сумму от 0,01 до 100 000 рублей."
)


def smart_reply_grammar() -> list[str]:
    """Vocabulary for a live reply, including rejection and unknown speech.

    Vosk's full language model often hears isolated «бери» as «двери».
    A small vocabulary improves these short replies, while [unk] and negative
    words prevent forcing every utterance into one of the allowed actions.
    The strict parser remains the authority after recognition.
    """
    words = set(_UNITS) | set(_TEENS) | set(_TENS) | set(_HUNDREDS)
    words.update(re.findall(r"[а-яё]+", _ACCEPT + _SKIP + _BID + _OBJECT))
    words.update(
        "ставку ставка за пожалуйста рублей рубля рубль копейка копейку копейки копеек "
        "целых целая десятых сотых тысяча тысячу тысячи тысяч запятая точка "
        "не нет ни надо нельзя минус плюс отмена отменить я передумал передумала "
        "и или если может можно наверное потом".split()
    )
    # Keep residual offer narration recognizable after the TTS gate opens.
    # The strict parser rejects these words and bare amounts;
    # do not force speaker echo into the smaller action-only vocabulary.
    words.update("от район района до го километр километра километров подачи примерно менее минут минута минуты".split())
    words.add("берём")
    return sorted(words) + ["[unk]"]


def _under_thousand(words: list[str]) -> int | None:
    """Parse ordered hundreds/tens/units, rejecting ambiguous digit sequences."""
    if not words:
        return None
    if len(words) == 1 and words[0] in _UNITS:
        return _UNITS[words[0]]
    value = 0
    index = 0
    if words[index] in _HUNDREDS:
        value = _HUNDREDS[words[index]]
        index += 1
    if index < len(words) and words[index] in _TEENS:
        value += _TEENS[words[index]]
        index += 1
    else:
        if index < len(words) and words[index] in _TENS:
            value += _TENS[words[index]]
            index += 1
        if index < len(words) and words[index] in _UNITS and _UNITS[words[index]] > 0:
            value += _UNITS[words[index]]
            index += 1
    return value if index == len(words) else None


def _integer(text: str) -> int | None:
    if re.fullmatch(r"[0-9]+", text):
        return int(text)
    words = text.split()
    scales = [
        i
        for i, word in enumerate(words)
        if word in {"тысяча", "тысячу", "тысячи", "тысяч"}
    ]
    if not scales:
        return _under_thousand(words)
    if len(scales) != 1:
        return None
    index = scales[0]
    prefix = _under_thousand(words[:index]) if index else 1
    tail = _under_thousand(words[index + 1 :]) if index + 1 < len(words) else 0
    if prefix is None or prefix <= 0 or tail is None:
        return None
    return prefix * 1000 + tail


def _money(text: str) -> Decimal | None:
    # Explicit rubles/kopecks, including the typical unpunctuated ASR output.
    parts = re.fullmatch(rf"(.+?) {_RUBLES}(?: (?:и )?(.+?) {_KOPECKS})?", text)
    if parts and parts[2] is not None:
        whole, minor = _integer(parts[1]), _integer(parts[2])
        if whole is None or minor is None or not 0 <= minor <= 99:
            return None
        return Decimal(whole) + Decimal(minor) / 100
    if parts:
        text = parts[1]
    # Digits must have a single amount and at most two decimal positions.
    if re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]{1,2})?", text):
        try:
            return Decimal(text.replace(" ", "").replace(",", "."))
        except InvalidOperation:
            return None
    fraction = re.fullmatch(r"(.+?) цел(?:ая|ых) (.+?) (десятых|сотых)", text)
    if fraction:
        whole, minor = _integer(fraction[1]), _integer(fraction[2])
        scale = 10 if fraction[3] == "десятых" else 100
        if whole is None or minor is None or not 0 <= minor < scale:
            return None
        return Decimal(whole) + Decimal(minor) / scale
    spoken_decimal = re.fullmatch(r"(.+?) (?:запятая|точка) (.+)", text)
    if spoken_decimal:
        whole = _integer(spoken_decimal[1])
        digits = spoken_decimal[2]
        if not re.fullmatch(r"[0-9]{1,2}", digits):
            words = digits.split()
            if 1 <= len(words) <= 2 and all(word in _UNITS for word in words):
                digits = "".join(str(_UNITS[word]) for word in words)
            else:
                fraction_value = _integer(digits)
                digits = str(fraction_value) if fraction_value is not None else ""
        if whole is None or not re.fullmatch(r"[0-9]{1,2}", digits):
            return None
        return Decimal(whole) + Decimal(digits) / (10 ** len(digits))
    whole = _integer(text)
    return None if whole is None else Decimal(whole)


def parse_smart_reply(text: str) -> dict:
    """Return accept, skip, bid+price, or clarify without executing anything."""
    unknown = {"action": "clarify", "message": _CLARIFY}
    if not isinstance(text, str) or not text.strip() or len(text) > 500:
        return unknown
    clean = " ".join(text.lower().replace("ё", "е").split()).strip(' .,!?:;"«»')
    # Negative prices must not become positive after punctuation normalization.
    if any(symbol in clean for symbol in ("-", "−", "–", "+")):
        return unknown
    clean = re.sub(r"^пожалуйста[, ]+", "", clean)
    clean = re.sub(r"[, ]+пожалуйста$", "", clean)
    if re.fullmatch(_ACCEPT + _OBJECT, clean):
        return {"action": "accept"}
    if re.fullmatch(_SKIP + _OBJECT, clean):
        return {"action": "skip"}
    matched = re.fullmatch(
        rf"(?:{_BID}(?: ставку)?|ставка|{_ACCEPT}{_OBJECT} за) (.+)", clean
    )
    if not matched:
        return unknown
    price = _money(matched[1])
    if price is None or not Decimal("0") < price <= Decimal("100000"):
        return unknown
    return {"action": "bid", "price": float(price)}
