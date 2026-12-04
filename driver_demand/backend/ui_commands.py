"""Conservative Russian interface commands with a shared frozen MiniLM encoder.

Exact commands take a sub-millisecond grammar path. Less literal wording uses
nearest semantic examples, but an embedding never grants permission to mutate
an order: an explicit imperative and fully parsed entities are also required.
The API resolves ordinals against the client's visible list and revalidates the
order immediately before an action. This module has no side effects.
"""

from __future__ import annotations

from collections import OrderedDict
from decimal import Decimal
from functools import lru_cache
import re
import threading

import numpy as np

from .embedding import EmbeddingUnavailable
from .advice_commands import AI_REFERENCE, explicit_advice_action
from .intent_router import INTENTS, default_router
from .smart_commands import _money


SEMANTIC_EXAMPLES = {
    "accept_order": (
        "Прими первый заказ", "Возьми второй выгодный заказ", "Забронируй эту заявку",
        "Соглашайся на первый заказ", "Подтверди принятие этого заказа",
        "Хочу принять этот заказ", "Можешь взять этот заказ", "Давай заберем заказ",
    ),
    "bid_order": (
        "Предложи первому выгодному заказу двести рублей", "Поставь на этот заказ триста рублей",
        "Отправь пассажиру первого заказа ставку двести рублей", "Предложи этому заказу ставку AI",
        "Назначь этому заказу цену триста рублей", "Сделай ставку на выбранный заказ",
    ),
    "complete_trip": (
        "Заверши текущую поездку", "Закончить поездку", "Отметь поездку завершенной",
        "Закончи текущий заказ", "Поставь отметку о завершении поездки",
        "Закрой поездку", "Мы приехали, заверши поездку", "Отметь поездку выполненной",
    ),
    "skip_trip": (
        "Пропусти время текущей поездки", "Скипни поездку", "Перемотай поездку до смарт уведомления",
    ),
    "open_order": (
        "Открой первый заказ", "Покажи подробности второго выгодного заказа",
        "Разверни карточку этого заказа", "Дай посмотреть первый заказ",
        "Что там в этом заказе", "Расскажи подробнее об этом заказе", "Хочу увидеть карточку заказа",
    ),
    "close": (
        "Закрой карточку заказа", "Сверни это окно", "Вернись к списку заказов", "Убери окно с подробностями заказа",
        "Убрать карточку с экрана", "Свернуть подробности заказа", "Хочу закрыть окно с информацией",
    ),
    "navigate": (
        "Открой ленту заказов", "Переключись на вкладку доходы", "Покажи выбор района",
        "Открой вкладку приоритет", "Покажи оплату",
        "Переключи на экран доходов", "Перейди к выбору района",
        "Мне нужен раздел оплаты", "Хочу увидеть страницу с доходами",
    ),
    "scroll": ("Прокрути список вниз", "Листай вверх", "Покажи заказы ниже в списке", "Покажи следующие заказы", "Можно ниже по списку"),
    "notifications": ("Включи уведомления о заказах", "Выключи уведомления", "Поставь статус свободен", "Отключи оповещения о новых заказах", "Хочу получать уведомления о заказах"),
    "current_zone": (
        "В каком мы районе?", "Где я сейчас нахожусь?", "Назови мой текущий район",
        "Какой сейчас у водителя район?", "Подскажи наше местоположение",
        "В каком районе находится моя машина", "Скажи где я нахожусь сейчас",
    ),
    "trip_info": (
        "Расскажи о текущей поездке", "Сколько осталось до завершения поездки?",
        "Куда мы сейчас едем?", "Назови адрес назначения текущего заказа", "Назови район высадки текущего заказа",
        "В какой район везу пассажира", "Сколько минут еще осталось ехать", "Где заканчивается эта поездка",
        "Долго ли еще ехать до места назначения", "Сколько времени осталось до пункта Б",
    ),
    "help": ("Что ты умеешь?", "Какие голосовые команды доступны?", "Как управлять приложением голосом?", "Перечисли с чем ты можешь помочь"),
    "assistant": tuple(example for _, examples in INTENTS.values() for example in examples),
    "unsupported": (
        "Включи музыку", "Позвони пассажиру", "Какая погода завтра?", "Отмени заказ",
        "Не принимай заказ", "Если будет выгодно возьми заказ", "Я сказал ему прими первый заказ",
        "Когда ты примешь этот заказ?", "Как принять заказ?", "Удали все поездки", "Спасибо",
    ),
}

_ORDINAL_STEMS = (
    "перв", "втор", "трет", "четверт", "пят", "шест", "седьм", "восьм", "девят", "десят",
    "одиннадцат", "двенадцат", "тринадцат", "четырнадцат", "пятнадцат", "шестнадцат",
    "семнадцат", "восемнадцат", "девятнадцат", "двадцат",
)
_ORDINALS = {
    stem + ending: value
    for value, stem in enumerate(_ORDINAL_STEMS, 1)
    for ending in ("ый", "ой", "ий", "ую", "ая", "ое", "ее", "ому", "ему", "ого", "его", "ым", "им", "ом", "ем")
}
_ORDINALS.update({"третий": 3, "третью": 3, "третья": 3, "третье": 3, "третьему": 3, "третьего": 3})
_ORDER_WORD = r"(?:заказ(?:а|у|ом|е|ы|ов)?|заявк(?:а|у|и|е|ой|ою)|предложени(?:е|я|ю|ем|и))"
_REFERENCE_NOUN = rf"(?:{_ORDER_WORD}|карточк(?:а|у|и|е|ой))"
_CURRENT_WORD = r"(?:этот|этого|этому|эту|этой|этим|это|текущ(?:ий|его|ему|ую|ей|им)|открыт(?:ый|ого|ому|ую|ой|ым)|выбранн(?:ый|ого|ому|ую|ой|ым)|данн(?:ый|ого|ому|ую|ой|ым)|его|ее)"
_PROFIT_WORD = r"выгодн(?:ый|ого|ому|ым|ом|ые|ых|ыми|ая|ую|ой)"
_ACCEPT = r"(?:прими|принять|принимай|возьми|взять|бери|забери|забирай)"
_BID = r"(?:предложи|предложить|предлагай|поставь|поставить|ставь|выстави|выставить|отправь)"
_COMPLETE = r"(?:заверши|завершить|закончить|закончи|заканчивай|завершай)"
_OPEN = r"(?:открой|открыть|открывай|покажи|показать|показывай|разверни|разворачивай|раскрой|раскрывай|отобрази|отображай)"
_TRIP = r"(?:(?:эту|текущую|мою) )?(?:поездку|доставку)|(?:(?:этот|текущий|мой) )?заказ"
_AI = AI_REFERENCE
_ACTION_WORDS = rf"\b(?:{_ACCEPT}|{_BID}|{_COMPLETE}|{_OPEN}|закрой|закрыть|скип|скипни|пропусти|включи|выключи|листай|прокрути|забронируй|соглашайся|подтверди)\b"
_UI_IMPERATIVE = r"\b(?:прими|принимай|возьми|бери|забери|забирай|предложи|предлагай|поставь|ставь|выстави|отправь|заверши|закончи|заканчивай|завершай|открой|покажи|разверни|раскрой|закрой|сверни|убери|скип|скипни|пропусти|перемотай|промотай|включи|выключи|листай|прокрути|забронируй|соглашайся|подтверди|отметь|пометь)\b"
_NEGATIVE = r"\b(?:не|нет|ни|нельзя|минус|плюс|отменяй|отмени|отмена|передумал|передумала)\b"
_CONDITIONAL = r"\b(?:если|когда-нибудь|вдруг|может|наверное|потом|позже|завтра|или|либо|сказал|сказала|говорил|говорила|фраза|фразу|команда|команду|попросил|попросила|цитата)\b"
_TAB_PATTERNS = {
    "orders": r"(?:заказы|заказов|ленту|лента|ленту заказов|список заказов)",
    "income": r"(?:доход|доходы|доходов|доходами|с моими доходами|заработок)",
    "priority": r"(?:приоритет|приоритета|уведомления|уведомлений|смарт уведомления)",
    "payment": r"(?:оплата|оплату|оплаты)",
    "zone": r"(?:район|районы|района|выбор района|выбора района|смену района)",
}
_TAB_ORDER = ("orders", "income", "priority", "payment", "zone")


def _navigation(text: str) -> dict | None:
    match = re.fullmatch(r"(?:открой|открыть|покажи|показать|перейди (?:в|во|на)|переключи(?:сь)? (?:в|во|на)) (.+)", text)
    if not match:
        return None
    tail = match[1]
    position = None
    section = re.fullmatch(r"(?:(\S+) )?(?:вкладку|раздел|экран|страницу)(?: (.+))?", tail)
    if section:
        position, tail = section[1], section[2] or ""
        # The ordinal refers to fixed navigation, never to a changing feed.
        numbered = re.fullmatch(r"(?:номер )?([1-5])(?:-?(?:ю|ую|й|ый))?", tail)
        if not position and numbered:
            position, tail = numbered[1], ""
    tab = next((name for name, pattern in _TAB_PATTERNS.items() if re.fullmatch(pattern, tail)), None)
    if position:
        index = _ORDINALS.get(position)
        numeric = re.fullmatch(r"([0-9]+)(?:-?(?:ю|ую|й|ый))?", position)
        if numeric:
            index = int(numeric[1])
        if index is None or not 1 <= index <= len(_TAB_ORDER):
            return None
        numbered_tab = _TAB_ORDER[index - 1]
        if tail and tab != numbered_tab:
            return _clarify(text, "conflicting_tab", "Вкладки не совпадают. Назовите одну.")
        tab = numbered_tab
    return _matched(text, "navigate", tab=tab) if tab else None


def _semantic_text(text: str) -> str:
    """Keep the intent; order positions and money are parsed separately.

    Ordinals otherwise dominate MiniLM similarity: 'look at the second order'
    can be closer to 'accept the second order' than 'open the first order'.
    Apply identical masking to anchors and queries, never to the entity parser.
    """
    text = text.lower().replace("ё", "е")
    text = " ".join(word for word in text.split() if word not in _ORDINALS)
    text = re.sub(rf"\b{_PROFIT_WORD}\b|\b[0-9]+(?:[.,][0-9]+)?(?:-?(?:й|ый|ой|ий|му|ому|го|ого|ую))?\b", "", text)
    text = re.sub(rf"\b{_ORDER_WORD}\b", "заказ", text)
    return " ".join(text.split())


def _clarify(text: str, reason: str, message: str = "Повторите одну команду.") -> dict:
    return {"status": "clarify", "text": text, "reason": reason, "message": message}


def _matched(text: str, action: str, **fields) -> dict:
    return {"status": "matched", "text": text, "action": action, "method": "strict_grammar", **fields}


def _selector(text: str) -> dict | None:
    """Consume the whole reference; unparsed qualifiers must never disappear."""
    text = text.strip()
    # Observed noun-only ASR errors. Never fuzzy-correct an action, number,
    # price or negation, and never drop an unknown word from the reference.
    text = re.sub(r"\b(?:закза|зака)\b", "заказ", text)
    if re.fullmatch(r"(?:заказы|заказов|заявки|предложения|карточки)", text):
        return None  # plural orders do not identify the currently opened card
    text = re.sub(r"^(?:на|по|к|для|у|о|об|про) ", "", text)
    text = re.sub(r"^(?:(?:всю|полную|подробную|полной|подробной) )?(?:карточк[ауие]|подробности|подробностям|детали|деталям|информацию о) ", "", text)
    text = re.sub(r"\bкарточк(?:а|у|и|е|ой)\b", "заказ", text)
    # A passenger reference is only an order reference when the rest fully
    # identifies that order. Never use a passenger number as an order number.
    if re.match(r"пассажир[ау] ", text) and re.search(rf"\b{_ORDER_WORD}\b", text):
        text = re.sub(r"^пассажир[ау] ", "", text)
    text = re.sub(r" (?:из|в|по) (?:списка|списке|списку|ленты|ленте)$", "", text)
    text = re.sub(r" по (?:счету|очереди)\b", "", text)
    # Deictic words can qualify the same explicit queued reference, but an
    # explicit current-card selector must not silently become the queued one.
    text = re.sub(r"^(?:вот |тот |того |тому |ту |той )+(?=следующ)", "", text)
    text = re.sub(r"^вот (?=" + _CURRENT_WORD + r"\b)", "", text)
    text = re.sub(r" (?:в очереди|на очереди)$", "", text)
    text = re.sub(rf"^({_ORDER_WORD}) (?:который |которая |которое )?(?:идет |будет )?следующ(?:им|ей)$", "следующий заказ", text)
    text = re.sub(rf"^({_ORDER_WORD}) (?:который |которая |которое )?(?:сейчас )?открыт(?:а|о)?(?: на экране)?$", "открытый заказ", text)
    profitable = bool(re.search(rf"\b{_PROFIT_WORD}\b", text))
    text = re.sub(r"\bиз выгодных(?: заказов)?\b", "", text)
    text = re.sub(rf"\b{_PROFIT_WORD}\b", "", text)
    text = " ".join(text.split())
    text = re.sub(r"\bсам(?:ый|ую|ому|ого) (перв\w+)\b", r"\1", text)
    identity = re.fullmatch(rf"(?:{_ORDER_WORD} )?(?:номер|номером|№)\s*([0-9]{{1,18}})", text)
    if identity:
        return {"kind": "id", "order_id": identity[1], "profitable": profitable}
    text = re.sub(rf"\b{_ORDER_WORD}\b", "", text).strip()
    text = " ".join(text.split())
    if re.fullmatch(rf"(?:{_CURRENT_WORD})?", text):
        # 'A profitable order' does not identify a target. Never choose for the driver.
        return None if profitable else {"kind": "current", "profitable": False}
    if re.fullmatch(r"следующ(?:ий|его|ему|ую|ей)", text):
        return {"kind": "next", "profitable": profitable}
    if text in _ORDINALS:
        return {"kind": "ordinal", "index": _ORDINALS[text], "profitable": profitable}
    numeric = re.fullmatch(r"([0-9]{1,3})(?:-?(?:й|ый|ой|ий|му|ому|го|ого|ую))?", text)
    if numeric and 1 <= int(numeric[1]) <= 100:
        return {"kind": "ordinal", "index": int(numeric[1]), "profitable": profitable}
    return None


def _price(text: str) -> float | None:
    value = _money(text.strip())
    return float(value) if value is not None and Decimal("0") < value <= Decimal("100000") else None


def _bid_parts(text: str) -> dict | None:
    """Split only where both the target and a single exact amount fully parse."""
    text = re.sub(r"^(?:на|по) ", "", text.strip())
    text = re.sub(r"^(?:ставку|цену|сумму) ", "", text)
    # Android uses the AI price frozen in the displayed order card. The normal
    # mutation endpoint still revalidates the selected order before accepting it.
    ai = re.fullmatch(rf"(?:(.*?) )?(?:(?:ставку|цену|сумму) )?(?:{_AI}|по рекомендации { _AI })", text)
    if ai:
        selector = _selector(ai[1] or "")
        if selector is not None:
            return {"selector": selector, "price_mode": "ai"}
    ai_first = re.fullmatch(rf"(?:{_AI})(?: ставку| цену)?(?: (?:для|на|по))? (.+)", text)
    if ai_first and (selector := _selector(ai_first[1])) is not None:
        return {"selector": selector, "price_mode": "ai"}
    words = text.split()
    options = []
    # Both 'первому заказу 200' and '200 рублей за первый заказ' are common ASR forms.
    for index in range(len(words) + 1):
        target = " ".join(words[:index])
        amount = " ".join(words[index:])
        target = re.sub(r" (?:ставку|цену|сумму)$", "", target)
        amount = re.sub(r"^(?:ставку|цену|сумму|за|в размере) ", "", amount)
        selector = _selector(target)
        price = _price(amount)
        if selector is not None and price is not None:
            options.append({"selector": selector, "price_mode": "explicit", "price": price})
    for match in re.finditer(r" (?:для|на|за|по) ", text):
        amount, target = text[:match.start()], text[match.end():]
        selector, price = _selector(target), _price(amount)
        if selector is not None and price is not None:
            options.append({"selector": selector, "price_mode": "explicit", "price": price})
    # Amount before target is equally explicit: "200 рублей второму заказу".
    # A bare number after another amount is NOT an ordinal ("200 50").
    for index in range(1, len(words)):
        amount, target = " ".join(words[:index]), " ".join(words[index:])
        if not (re.search(rf"\b{_ORDER_WORD}\b", target)
                or any(word in _ORDINALS for word in target.split())
                or re.fullmatch(_CURRENT_WORD, target)):
            continue
        selector, price = _selector(target), _price(amount)
        if selector is not None and price is not None:
            options.append({"selector": selector, "price_mode": "explicit", "price": price})
    distinct = {repr(option): option for option in options}
    return next(iter(distinct.values())) if len(distinct) == 1 else None


def _advice(text: str) -> bool:
    # These are read-only recommendations handled by the existing seven functions.
    # In particular, 'Не пора ли отдохнуть?' is not a forbidden negative command.
    return explicit_advice_action(text) is not None or bool(re.match(
        r"(?:где (?:выгод|лучше|ждать|сейчас (?:больше|выгод))|куда (?:ехать после|поехать после|после|переехать)|"
        r"когда (?:выгоднее|лучше|мне сделать|сделать|выйти|начать|закончить)|"
        r"(?:составь|покажи|подведи) (?:план|итоги|отчет)|"
        r"(?:покажи|найди|подскажи) (?:самые )?(?:выгодные|прибыльные) заказы|"
        r"(?:какую (?:цену|ставку)|сколько (?:поставить|я заработал|заказов я|поездок я))|"
        r"(?:не пора ли|пора ли|стоит ли) (?:мне )?(?:сделать перерыв|отдохнуть)|"
        r"я устал|итог(?:и)? дня|план смены)", text))


def _assistant(text: str, **fields) -> dict:
    """Retain explicit advice targets for the same frozen-list resolver.

    An embedding chooses the function, never an entity. Maximal complete
    references win over their own shorter suffix ("второго заказа"/"заказа").
    Separate or unparsed ordinals are a clarification, not the current card.
    """
    words = text.split()
    candidates = []
    for start in range(len(words)):
        for end in range(start + 1, min(len(words), start + 12) + 1):
            phrase = " ".join(words[start:end])
            if not (re.search(rf"\b{_REFERENCE_NOUN}\b", phrase)
                    or end == len(words) and any(word in _ORDINALS for word in words[start:end])):
                continue
            selector = _selector(phrase)
            if selector is not None:
                candidates.append((start, end, selector))
    maximal = [row for row in candidates if not any(
        other[0] <= row[0] and other[1] >= row[1] and other[:2] != row[:2] for other in candidates)]
    qualified = [row for row in maximal if row[2]['kind'] != 'current'
                 or re.search(rf"\b{_CURRENT_WORD}\b", " ".join(words[row[0]:row[1]]))]
    # A generic plural ("где ждать заказы") has no card reference at all.
    references = qualified
    mentioned_ordinals = {i for i, word in enumerate(words)
                          if (word in _ORDINALS or re.fullmatch(r"\d+-?(?:й|ый|ой|ий|му|ому|го|ого|ую)", word))
                          and (i == len(words) - 1 or any(re.fullmatch(_REFERENCE_NOUN, part)
                               for part in words[i + 1:i + 4]))
                          and not (i + 1 < len(words) and re.match(r"половин|час|день|дня|район", words[i + 1]))}
    mentioned_ids = {i for i, word in enumerate(words) if word in {'номер', 'номером', '№'}
                     and i > 0 and re.fullmatch(_REFERENCE_NOUN, words[i - 1])}
    mentioned_current = {i for i, word in enumerate(words)
                         if re.fullmatch(_CURRENT_WORD, word)
                         and any(re.fullmatch(_REFERENCE_NOUN, part) for part in words[i + 1:i + 4])}
    covered = {i for start, end, _ in references for i in range(start, end)}
    if len(references) > 1 or (mentioned_ordinals | mentioned_ids | mentioned_current) - covered:
        return _clarify(text, "ambiguous_advice_target", "Назовите один заказ.")
    result = {"status": "assistant", "text": text, **fields}
    if references:
        result['selector'] = references[0][2]
    return result


def _polite(text: str) -> str:
    # These words do not carry a condition, action, target or amount. Never
    # remove 'может', 'если', 'не', 'потом' or arbitrary unknown filler.
    return " ".join(re.sub(r"\b(?:пожалуйста|плиз|будь добр(?:а)?|будьте добры|прошу тебя|прошу вас)\b", "", text).split())


def _request_body(text: str) -> str | None:
    """Addressed requests, not permission questions or past-tense reports."""
    match = re.fullmatch(
        r"(?:ты можешь|можешь|можете|мог бы ты|могли бы вы|прошу(?: тебя| вас)?|"
        r"будь добр(?:а)?|будьте добры|(?:я )?хочу|(?:я )?хотел бы|мне хотелось бы|"
        r"можно тебя попросить|мне нужно|мне надо) (.+)", text)
    return match[1] if match else None


def _read_only_advice_candidate(text: str) -> bool:
    # Advice may include alternatives, tomorrow, a negative question or two
    # time bounds. The exception cannot authorize a UI mutation anywhere.
    if _mutation_mention(text) or re.match(r"(?:не (?:надо|нужно)|давай(?:те)? не)\b", text):
        return False
    if re.match(r"не\b", text) and not _advice_question(text):
        return False
    mutation = rf"\b(?:{_ACCEPT}|{_BID}|{_COMPLETE}|забронируй|соглашайся|подтверди|отметь|пометь|скипни|перемотай|включи|выключи|отключи)\b"
    # Infinitives in questions are data: "сколько предложить", "где ждать".
    imperatives = re.sub(r"\|(?:принять|взять|предложить|поставить|выставить|завершить|закончить)", "", mutation)
    # The semantic advisor, not a second list of topic nouns, decides whether
    # this read-only statement is about one of its seven supported functions.
    return not bool(re.search(imperatives, text))


def _advice_question(text: str) -> bool:
    """Recognize a question/evaluation, not permission to change an order.

    This describes grammatical purpose rather than supported topics; the
    advisory model still has to recognize one of its seven actual functions.
    """
    imperatives = re.findall(_UI_IMPERATIVE, text)
    if any(word != 'покажи' for word in imperatives):
        return False
    if re.search(r"\b(?:примите|возьмите|берите|заберите|принимайте|завершите|закончите|закройте|откройте|выставите|отправьте)\b", text):
        return False
    body = _request_body(text)
    if body and re.match(rf"(?:{_ACCEPT}|{_BID}|{_COMPLETE}|забронировать|брать|забрать)\b", body):
        return False
    if re.match(r"не \w+", text) and not re.search(r"\bли\b", text):
        return False
    return bool(re.search(r"\b(?:ли|кто|что|какой|какая|какие|какую|какого|сколько|где|куда|когда|почему|зачем|насколько)\b", text)
                or re.match(r"(?:оцени|сравни|посоветуй|подскажи|рассчитай|подсчитай|посчитай|проанализируй|подведи|расскажи|скажи|покажи)\b", body or text))


def _mutation_mention(text: str) -> bool:
    """Keep incomplete/reported/conditional actions out of advisor fallback.

    Asking which bid/order to choose is read-only. Reporting that somebody
    took an order is not a request for a recommendation merely because a
    sentence encoder happens to pick that neighbour.
    """
    text = re.sub(r"\bвзять паузу\b", "перерыв", text)
    read_only_question = _advice_question(text)
    question = read_only_question or bool(re.search(r"\b(?:какую (?:цену|ставку)|сколько (?:разумно |лучше )?(?:предложить|поставить|запросить)|за сколько|какой заказ|что (?:лучше |сейчас )?(?:выгоднее|взять|выбрать)|стоит ли)\b", text)
                    or re.match(r"(?:оцени|подбери|посоветуй|подскажи).*\b(?:цену|ставку|ценник)\b", text))
    imperative = re.search(_UI_IMPERATIVE, text)
    if read_only_question or question and not imperative:
        return False
    return bool(re.search(rf"\b(?:{_ACCEPT}|{_BID}|{_COMPLETE}|брать|беру|берем|возьмем|возьму|взял|взяли|приму|примем|принял|приняли|забронируй|бронируй|зарезервируй|согласись|забрать)\b", text)
                or re.match(r"(?:дай|назначь|назначить|сделай|сделать) .*(?:цену|ставку|предложение)", text))


class UiCommandRouter:
    """Pure intent and entity parser. One process shares encoder and cached vectors."""

    def __init__(self, encoder=None, *, min_similarity: float = .60, min_margin: float = .025, advice_router=None):
        self._shared_encoder = encoder is None
        self.encoder = encoder if encoder is not None else default_router().encoder
        # Unit/integration stubs may inject a read-only advisor. A custom UI
        # encoder never implicitly loads production model weights in tests.
        self.advice_router = advice_router if advice_router is not None else (default_router() if self._shared_encoder else None)
        self.min_similarity = min_similarity
        self.min_margin = min_margin
        self._lock = threading.Lock()
        self._examples = [(action, example) for action, examples in SEMANTIC_EXAMPLES.items() for example in examples]
        self._vectors = None
        self._cache: OrderedDict[str, dict] = OrderedDict()

    @property
    def semantic_ready(self) -> bool:
        return self._vectors is not None

    def warmup(self) -> None:
        with self._lock:
            if self._vectors is None:
                self._vectors = self.encoder.encode([_semantic_text(example) for _, example in self._examples])
        if self._shared_encoder:
            default_router().warmup()

    def _semantic(self, text: str) -> dict:
        with self._lock:
            if text in self._cache:
                self._cache.move_to_end(text)
                return dict(self._cache[text])
            if self._vectors is None:
                self._vectors = self.encoder.encode([_semantic_text(example) for _, example in self._examples])
            similarities = self._vectors @ self.encoder.encode([_semantic_text(text)])[0]
            scores = {}
            for (action, _), score in zip(self._examples, similarities):
                scores[action] = max(scores.get(action, -1.0), float(score))
            ranked = sorted(scores, key=scores.get, reverse=True)
            score, margin = scores[ranked[0]], scores[ranked[0]] - scores[ranked[1]]
            result = {
                "action": ranked[0], "score": round(score, 5), "margin": round(margin, 5),
                "matched": score >= self.min_similarity and margin >= self.min_margin,
                "model": self.encoder.model_id, "score_meaning": "cosine_similarity_not_probability",
            }
            self._cache[text] = result
            while len(self._cache) > 256:
                self._cache.popitem(last=False)
            return dict(result)

    def route(self, text: str) -> dict:
        result = self._route(text)
        # Structural parsing uses a separate working string. Neither an alias
        # nor an entity mask may rewrite the phrase sent to the advisor/logs.
        if isinstance(text, str) and text.strip() and len(text) <= 500:
            original = re.sub(r"^эй[, ]+драйви[,.!?: ]*", "", text.strip(), flags=re.I).strip()
            result['text'] = original
        return result

    def _route(self, text: str) -> dict:
        if not isinstance(text, str) or not text.strip() or len(text) > 500:
            return _clarify("", "invalid_text")
        clean = " ".join(text.lower().replace("ё", "е").split())
        clean = re.sub(r"^эй[, ]+драйви[,.!?: ]*", "", clean).strip()
        # Some ASR models quote a tab label. This exception is deliberately
        # restricted to a complete known navigation target, never order actions.
        quoted_tab = re.fullmatch(r'([^"«»“”\']+)["«“]([^"»”]+)["»”][.!?]*', clean)
        if quoted_tab and any(re.fullmatch(pattern, quoted_tab[2]) for pattern in _TAB_PATTERNS.values()):
            unquoted = quoted_tab[1] + quoted_tab[2]
            if _navigation(unquoted) is not None:
                clean = unquoted
        if any(quote in clean for quote in ('"', "«", "»", "“", "”", "'")):
            return _clarify(clean, "quoted_command")
        clean = clean.rstrip(" .!?;")
        clean = re.sub(r"(?<!\d),(?!\d)", " ", clean)
        clean = _polite(clean)
        # Explicit joint imperatives are commands, unlike narrative 'я принимаю'.
        joint = {
            "примем": "прими", "возьмем": "возьми", "предложим": "предложи",
            "поставим": "поставь", "завершим": "заверши", "закончим": "закончи",
            "откроем": "открой", "закроем": "закрой",
            "заберем": "забери", "пролистаем": "пролистай", "перемотаем": "перемотай",
        }
        for verb, imperative in joint.items():
            clean = re.sub(rf"^давай(?:те)? {verb}\b", imperative, clean)
        clean = re.sub(r"^поездка закончена (заверши) (?:ее|поездку)$", r"\1 поездку", clean)
        if not clean:
            return _clarify(clean, "empty_command")
        if explicit_advice_action(clean) is not None:
            return _assistant(clean)
        if _advice(clean) and not re.search(_ACTION_WORDS, clean):
            return _assistant(clean)
        # Forecast questions can legitimately contain 'or', 'tomorrow', 'not'
        # and two time bounds. Do not apply mutation guards to that old read-only
        # route. An explicit UI imperative anywhere prevents this exception.
        advice_candidate = re.match(r"(?:оцени|сравни|подбери|посоветуй|планирую|во сколько|в какое время|где |когда |после |мне |продолжать |сколько поставить)", clean)
        advice_guard_conflict = re.search(_NEGATIVE + "|" + _CONDITIONAL + r"|\bи\b", clean)
        if advice_guard_conflict and (advice_candidate or _read_only_advice_candidate(clean) or _advice_question(clean)) and (not re.search(_UI_IMPERATIVE, clean) or _advice_question(clean)) and not _mutation_mention(clean):
            try:
                semantic = self._semantic(clean)
            except (EmbeddingUnavailable, RuntimeError, ValueError):
                semantic = None
            if semantic is not None and semantic["action"] == "assistant":
                return _assistant(clean, semantic=semantic)
            confirmed = self._confirmed_advice(clean, original_text=text)
            if confirmed is not None:
                return confirmed
        if re.search(_NEGATIVE, clean) or re.search(_CONDITIONAL, clean):
            return _clarify(clean, "negated_or_conditional")
        # A decimal comma and a numeric ordinal hyphen are data, not conjunctions.
        if re.search(r"(?:[+−–]|(?<!\d)-)|\b(?:затем|потом|одновременно)\b|\bи (?!\w+ копе[йе])", clean):
            return _clarify(clean, "multiple_or_unsafe_command")
        if len(re.findall(_ACTION_WORDS, clean)) > 1:
            return _clarify(clean, "multiple_commands")
        exact = self._strict(clean)
        if exact is not None and exact['status'] == 'matched':
            return exact
        # Only these explicit imperative aliases can authorize semantic mutations.
        guarded = self._guarded(clean) or self._composed(clean) or self._predicate_command(clean)
        if exact is not None and guarded is None:
            return exact
        if guarded is None and _advice(clean):
            return _assistant(clean)
        if guarded is None and _mutation_mention(clean):
            return _clarify(clean, 'incomplete_action', 'Уточните действие и заказ.')
        semantic_query = guarded.pop('_semantic_query', clean) if guarded is not None else clean
        try:
            semantic = self._semantic(semantic_query)
        except (EmbeddingUnavailable, RuntimeError, ValueError):
            # The existing assistant exposes its own model availability message.
            return _clarify(clean, "semantic_unavailable", "Не понял. Повторите команду.")
        if guarded is not None:
            # Read-only detail/location requests have closely related advice
            # neighbours. Their explicit full grammar allows a smaller margin.
            margin = .01 if guarded["action"] in {"open_order", "current_zone", "trip_info"} else self.min_margin
            agreement = semantic["score"] >= self.min_similarity and semantic["margin"] >= margin
            if agreement and semantic["action"] == guarded["action"]:
                return {**guarded, "method": "semantic_guarded", "semantic": {**semantic, "matched": True, "required_margin": margin,
                        "query": semantic_query}}
            return {**_clarify(clean, "semantic_disagreement"), "semantic": semantic}
        read_only = self._semantic_interface(clean, semantic)
        if read_only is not None:
            return {**read_only, 'method': 'semantic_slots', 'semantic': semantic}
        if semantic["action"] == "assistant":
            return _assistant(clean, semantic=semantic)
        confirmed = self._confirmed_advice(clean, original_text=text)
        if confirmed is not None:
            return confirmed
        return {**_clarify(clean, "ambiguous_or_unsupported"), "semantic": semantic}

    def _confirmed_advice(self, text: str, *, original_text: str | None = None) -> dict | None:
        if self.advice_router is None or _mutation_mention(text):
            return None
        if not (_read_only_advice_candidate(text) or _advice_question(text)):
            return None
        if re.search(_UI_IMPERATIVE, text) and not _advice_question(text):
            return None
        try:
            source = original_text if original_text is not None else text
            source = re.sub(r"^эй[, ]+драйви[,.!?: ]*", "", source.strip(), flags=re.I).strip()
            decision = self.advice_router.route(source)
        except (EmbeddingUnavailable, RuntimeError, ValueError):
            return None
        if decision.get('status') == 'matched':
            return _assistant(text, method='semantic_advisor', advice_semantic=decision)
        return None

    def _strict(self, text: str) -> dict | None:
        # A tab name or queued-card label after the wake word is read-only.
        # It cannot accept an order or infer an amount.
        if re.fullmatch(r"(?:следующ(?:ий|его|ему|ую|ей) (?:заказ|зака|закза)|(?:заказ|зака|закза) следующий)", text):
            return _matched(text, "open_order", selector={"kind": "next", "profitable": False})
        named_tab = next((name for name, pattern in _TAB_PATTERNS.items()
                          if re.fullmatch(pattern, text)), None)
        if named_tab:
            return _matched(text, "navigate", tab=named_tab)
        if re.fullmatch(r"вернись на ленту(?: заказов)?", text):
            return _matched(text, "navigate", tab="orders")
        if re.fullmatch(r"(?:включи|включить|разреши) уведомления(?: о (?:новых )?заказах)?|(?:я )?свободен|(?:поставь|установи) статус свободен", text):
            return _matched(text, "notifications", enabled=True)
        if re.fullmatch(r"(?:выключи|выключить|отключи|отключить) уведомления(?: о (?:новых )?заказах)?|(?:я )?занят|(?:поставь|установи) статус занят", text):
            return _matched(text, "notifications", enabled=False)
        if re.fullmatch(rf"{_COMPLETE} (?:{_TRIP})", text):
            return _matched(text, "complete_trip")
        if re.fullmatch(rf"{_COMPLETE} (?:ее|его)", text):
            return _matched(text, "complete_trip")
        if re.fullmatch(r"(?:скип|скипни|скипнуть)(?: (?:поездку|время|заказ))?|(?:пропусти|перемотай|промотай) (?:время|поездку|время поездки)(?: до смарт уведомления)?", text):
            return _matched(text, "skip_trip")
        accept = re.fullmatch(rf"{_ACCEPT}(?: (?:мне )?(.*))?", text)
        if accept:
            target = accept[1] or ""
            if " за " in f" {target} ":
                parts = _bid_parts(target)
                return _matched(text, "bid_order", **parts) if parts else _clarify(text, "invalid_price_or_target")
            selector = _selector(target)
            return _matched(text, "accept_order", selector=selector) if selector else _clarify(text, "missing_or_ambiguous_target", "Назовите номер заказа.")
        bid = re.fullmatch(rf"{_BID}(?: (?:мне )?(.*))?", text)
        if bid and not text.startswith("поставь отметку "):
            parts = _bid_parts(bid[1] or "")
            return _matched(text, "bid_order", **parts) if parts else _clarify(text, "invalid_price_or_target", "Назовите заказ и одну сумму.")
        reversed_bid = re.fullmatch(rf"(.+?) ({_BID}) (.+)", text)
        if reversed_bid and _selector(reversed_bid[1]) is not None:
            parts = _bid_parts(reversed_bid[1] + " " + reversed_bid[3])
            return _matched(text, "bid_order", **parts) if parts else _clarify(text, "invalid_price_or_target")
        if re.fullmatch(r"(?:закрой|закрыть|сверни|убери)(?: (?:это |эту |эти |текущую )?(?:окно|карточку|карточку заказа|подробности))?|назад|вернись(?: к списку заказов| в ленту)?", text):
            return _matched(text, "close")
        nav = _navigation(text)
        if nav is not None:
            return nav
        scroll = re.fullmatch(r"(?:прокрути|прокрутить|пролистай|листай|пролистать)(?: (?:ленту|список|заказы))? (вниз|вверх)(?: (?:ленту|список|заказы))?", text)
        if scroll:
            return _matched(text, "scroll", direction="down" if scroll[1] == "вниз" else "up")
        if re.fullmatch(r"(?:в каком (?:мы|я|ты|сейчас|мы сейчас|я сейчас|сейчас водитель) районе(?: (?:находимся|нахожусь))?|какой (?:у (?:меня|нас) )?(?:сейчас |текущий |мой )?район|где (?:мы|я)(?: сейчас)?(?: (?:находимся|нахожусь))?|(?:назови|покажи|подскажи) (?:мой |наш |текущий |мой текущий )?район)", text):
            return _matched(text, "current_zone")
        if re.fullmatch(r"(?:расскажи|покажи|скажи) (?:о |про )?(?:текущую|текущей|мою|моей) (?:поездку|поездке)|(?:куда (?:мы|я)(?: сейчас)? едем|куда едем|сколько(?: времени)? осталось(?: (?:до завершения|до конца|ехать))?(?: (?:поездки|заказа))?|(?:информация|подробности) (?:о текущей поездке|текущей поездки|текущего заказа))", text):
            return _matched(text, "trip_info")
        if re.fullmatch(r"(?:что ты умеешь|помощь|справка|какие (?:есть |доступны )?голосовые команды|какие голосовые команды доступны|как управлять (?:приложением )?голосом|расскажи что ты умеешь)", text):
            return _matched(text, "help")
        opened = re.fullmatch(rf"(?:{_OPEN}|нажми(?: на)?|перейди к) (?:мне )?(.+)", text)
        if opened:
            selector = _selector(opened[1])
            if selector is not None:
                return _matched(text, "open_order", selector=selector)
        return None

    def _guarded(self, text: str) -> dict | None:
        paused_notifications = re.fullmatch(r"(?:поставь(?:те)?|переведи(?:те)?) (?:(?:все|новые|мои) )?(?:уведомления|оповещения) на паузу", text)
        if paused_notifications:
            return {**_matched(text, 'notifications', enabled=False), '_semantic_query': 'выключи уведомления'}
        driver_status = re.fullmatch(r"(?:сделай|переведи|установи)(?: меня| мой статус| статус)?(?: в состояние| в режим)? (свободен|свободным|занят|занятым)", text)
        if driver_status:
            enabled = driver_status[1] in {'свободен', 'свободным'}
            return {**_matched(text, 'notifications', enabled=enabled), '_semantic_query': ('включи' if enabled else 'выключи') + ' уведомления о заказах'}
        accept = re.fullmatch(r"(?:забронируй|соглашайся на|подтверди принятие) (.+)", text)
        if accept and (selector := _selector(accept[1])) is not None:
            return _matched(text, "accept_order", selector=selector)
        if re.fullmatch(r"(?:отметь|пометь) (?:(?:текущую |эту )?поездку завершенной|(?:текущий |этот )?заказ завершенным)|поставь отметку о завершении поездки", text):
            return _matched(text, "complete_trip")
        opened = re.fullmatch(r"(?:дай посмотреть|хочу посмотреть|покажи мне подробности|выведи на экран) (.+)", text)
        if opened and (selector := _selector(opened[1])) is not None:
            return _matched(text, "open_order", selector=selector)
        if re.fullmatch(r"(?:подскажи|назови|уточни|скажи)(?: мне)? (?:наше |мое |текущее )?местоположение|(?:(?:подскажи|скажи) )?в каком районе (?:мы сейчас|я сейчас|мы|я|водитель)(?: (?:находимся|нахожусь|находится))?|где находится (?:сейчас )?водитель", text):
            return _matched(text, "current_zone")
        if re.fullmatch(r"(?:назови|скажи|подскажи) (?:адрес назначения|точку назначения|пункт назначения|район высадки)(?: текущего заказа| текущей поездки)?", text):
            return _matched(text, "trip_info")
        return None

    def _predicate_command(self, text: str) -> dict | None:
        """One explicit predicate, with fully consumed independent slots.

        Polite/request markers and grammatical order are not authorization by
        themselves. Narrative leftovers, a second target/action and conditional
        clauses cannot disappear when the predicate is recognized.
        """
        value = _request_body(text) or text
        value = re.sub(r"^(?:давай(?:те)?|теперь|ну) ", "", value)
        forms = {
            'accept_order': r"(?:прими(?:те)?|принимай(?:те)?|возьми(?:те)?|бери(?:те)?|забери(?:те)?|забирай(?:те)?|принять|взять|забрать|забронируй(?:те)?|забронировать|бронируй(?:те)?|зарезервируй(?:те)?|оформи(?:те)?|подтверди(?:те)?)",
            'complete_trip': r"(?:заверши(?:те)?|завершай(?:те)?|закончи(?:те)?|заканчивай(?:те)?|закрой(?:те)?|закрывай(?:те)?|завершить|закончить|закрыть|отметь(?:те)?|пометь(?:те)?)",
        }
        hits = [(action, match) for action, pattern in forms.items()
                for match in re.finditer(rf"\b{pattern}\b", value)]
        if len(hits) != 1:
            return None
        action, match = hits[0]
        before, after = value[:match.start()].strip(), value[match.end():].strip()
        if action == 'accept_order':
            before = '' if before == 'мне' else before
            after = '' if after in {'мне', 'сейчас'} else after
            if before and after:
                # Do not join two fragments around an action into a new target
                # ("выгодный заказ прими первый" has two possible readings).
                return None
            target = ' '.join(part for part in (before, after) if part)
            target = re.sub(r"^(?:мне |принятие )", '', target)
            target = re.sub(r" (?:мне|сейчас)$", '', target)
            selector = _selector(target)
            if selector is None:
                return None
            return {**_matched(text, action, selector=selector), '_semantic_query': 'прими этот заказ'}
        # A first clause can describe the already-completed physical trip.
        # Only known completion evidence is removable; 'он просил', future or
        # conditional descriptions remain unparsed and cannot end a trip.
        if before and re.fullmatch(r"(?:(?:мы|я) (?:уже )?(?:приехали|приехал|доехали|доехал)|(?:я )?(?:уже )?(?:довез|доставил|высадил) пассажира|пассажир (?:уже )?(?:вышел|доставлен|на месте)|поездка (?:уже )?(?:окончена|закончена|завершена))", before):
            before = ''
        target = ' '.join(part for part in (before, after) if part)
        if re.fullmatch(r"(?:отметь|пометь)(?:те)?", match[0]) and not re.search(r" (?:выполненной|законченной|завершенной|выполненным|законченным|завершенным)$", target):
            return None
        target = re.sub(r" (?:выполненной|законченной|завершенной|выполненным|законченным|завершенным)$", '', target)
        target = re.sub(r"^(?:уже |сейчас )| (?:уже|сейчас)$", '', target)
        if not re.fullmatch(rf"(?:{_TRIP}|ее|его)", target):
            return None
        return {**_matched(text, action), '_semantic_query': 'заверши текущую поездку'}

    def _semantic_interface(self, text: str, semantic: dict) -> dict | None:
        """Model-selected read-only actions plus separately validated UI slots.

        Location, trip information and help need no guessed target. Actions
        carrying a reference, direction or switch state must supply that slot
        explicitly. This fallback never accepts/bids/completes/skips a trip.
        """
        if not semantic.get('matched') or _mutation_mention(text):
            return None
        action = semantic['action']
        if action in {'current_zone', 'trip_info', 'help'}:
            # A requested district/order number is an external target, not a
            # question about this driver's current location or active trip.
            if re.search(r"\d|\b(?:номер|номером)\b", text):
                return None
            reference = _assistant(text)
            if reference['status'] != 'assistant' or reference.get('selector', {}).get('kind') in {'id', 'ordinal', 'next'}:
                return None
            return _matched(text, action)
        if action == 'close':
            # A cosine neighbour is insufficient to close an interface. Words
            # about completed orders occur in reports, without any UI command.
            if not re.search(r"\b(?:закрой(?:те)?|закрыть|сверни(?:те)?|свернуть|убери(?:те)?|убрать|назад|вернись|вернуться|верни меня)\b", text):
                return None
            if re.search(r"\b(?:приложение|сервер|поездку|заказ|заказы)\b", text) and not re.search(r"карточ|окн|подробност|лент|спис", text):
                return None
            return _matched(text, action)
        if action == 'open_order':
            reference = _assistant(text)
            if reference['status'] != 'assistant' or 'selector' not in reference:
                return None
            # Numeric data not consumed by an order reference is not safely
            # interpreted as part of that reference (price, district, etc.).
            selector = reference['selector']
            numeric = re.findall(r"\b\d+\b", text)
            if selector['kind'] == 'id':
                numeric = [number for number in numeric if number != selector['order_id']]
            elif selector['kind'] == 'ordinal':
                numeric = [number for number in numeric if number != str(selector['index'])]
            if numeric:
                return None
            return _matched(text, action, selector=selector)
        if action == 'navigate':
            tabs = {name for name, pattern in _TAB_PATTERNS.items()
                    if re.search(rf"\b{pattern}\b", text)}
            # Exact section ordinals are checked against the named tab too.
            indexes = {value for word, value in _ORDINALS.items()
                       if re.search(rf"\b{word}\b", text)}
            indexes.update(int(value) for value in re.findall(r"\b([1-9])(?:-?(?:й|ую|ой|му|ому))?\b", text))
            if re.search(r"\d", text) and not indexes:
                return None
            if len(indexes) > 1 or any(index > len(_TAB_ORDER) for index in indexes):
                return None
            if indexes:
                if not re.search(r"вклад|раздел|экран|страниц", text):
                    return None
                tab = _TAB_ORDER[next(iter(indexes)) - 1]
                if tabs and tabs != {tab}:
                    return None
                tabs.add(tab)
            if len(tabs) == 1:
                return _matched(text, action, tab=next(iter(tabs)))
            return None
        if action == 'scroll':
            if re.search(r"\d", text) or any(word in _ORDINALS for word in text.split()):
                return None
            up = bool(re.search(r"\b(?:вверх|выше|начало|началу|предыдущие)\b", text))
            down = bool(re.search(r"\b(?:вниз|ниже|дальше|вперед|конец|концу|следующие)\b", text))
            if up != down:
                return _matched(text, action, direction='up' if up else 'down')
            return None
        if action == 'notifications':
            if not re.search(r"\b(?:хочу|нужно|надо|сделай|переведи|включи(?:те)?|включить|активируй|разреши|возобнови|возобновить|присылай|отключи(?:те)?|отключить|выключи(?:те)?|выключить|приостанови|приостановить|останови(?:те)?|прекрати|перестань)\b", text):
                return None
            enabled = bool(re.search(r"\b(?:включи(?:те)?|включить|активируй|разреши|возобнови|возобновить|получать|присылай|приходили|свободен|свободным)\b", text))
            disabled = bool(re.search(r"\b(?:отключи(?:те)?|отключить|выключи(?:те)?|выключить|приостанови|приостановить|останови(?:те)?|прекрати|перестань|паузу|занят|занятым)\b", text))
            if enabled != disabled and re.search(r"уведомлен|оповещен|свободен|свободным|занят|занятым", text):
                return _matched(text, action, enabled=enabled)
        return None

    def _composed(self, text: str) -> dict | None:
        """Compose a complete request from independently validated pieces.

        No arbitrary word deletion, substring action execution, fuzzy number
        repair or target guessing. Every transformation consumes the whole
        sentence, and its resulting action still needs semantic agreement.
        """
        forms = []
        body = _request_body(text)
        if body:
            forms.append(body)
        starter = re.fullmatch(r"(?:давай|давайте|теперь|сейчас) (.+)", text)
        if starter:
            forms.append(starter[1])
        arrival = re.fullmatch(r"(?:мы (?:уже )?(?:приехали|доехали)|я (?:уже )?приехал|пассажир (?:уже )?вышел) (.+)", text)
        if arrival and re.match(rf"{_COMPLETE}\b", arrival[1]):
            forms.append(arrival[1])
        # Reference and predicate can change places without changing the slots.
        reverse = re.fullmatch(rf"(.+?) ({_ACCEPT}|{_OPEN}|{_BID})(?: (.+))?", text)
        if reverse and _selector(reverse[1]) is not None:
            forms.append(f"{reverse[2]} {reverse[1]}" + (f" {reverse[3]}" if reverse[3] else ""))
        for value in [text, *forms]:
            aliases = (
                (r"(?:забрать|бронируй|зарезервируй|согласись на) (.+)", r"прими \1"),
                (r"(?:сделай|сделать) (?:предложение|ставку) (.+)", r"предложи \1"),
                (r"(?:назначь|назначить|дай) (.+?) (?:цену|ставку) (.+)", r"предложи \1 \2"),
                (r"(?:закрой|закрыть) (?:(?:текущую|эту|мою) )?поездку", "заверши поездку"),
                (r"(?:отметь|пометь) (?:(?:текущую|эту|мою) )?поездку (?:выполненной|законченной)", "заверши поездку"),
                (r"(?:заверши|закончи) (?:уже |сейчас )?поездку(?: сейчас)?", "заверши поездку"),
                (r"(?:посмотреть|увидеть|показать|открыть)(?: подробнее)? (.+)", r"покажи \1"),
                (r"подробнее (?:посмотреть|увидеть) (.+)", r"покажи \1"),
                (r"(?:свернуть|убрать) (.+)", r"закрой \1"),
            )
            for pattern, replacement in aliases:
                if re.fullmatch(pattern, value):
                    forms.append(re.sub(pattern, replacement, value))
            ai = re.fullmatch(rf"({_BID}) (.+?) (?:(?:ту |рекомендованную |рекомендуемую |рассчитанную )?(?:цену|ставку)) (?:которую (?:считает|предлагает|рекомендует) {_AI}|от {_AI}|по (?:совету|рекомендации) {_AI})", value)
            if ai:
                forms.append(f'{ai[1]} {ai[2]} ставку ai')
            recommended = re.fullmatch(rf"({_BID}) (.+?) (?:рекомендованную|рекомендуемую) ставку", value)
            if recommended:
                forms.append(f'{recommended[1]} {recommended[2]} ставку ai')
        for value in forms:
            result = self._strict(value) or self._guarded(value)
            if result is not None and result['status'] == 'matched':
                # Slots have already been parsed in full. Normalize their
                # surface order for intent comparison: long IDs and a sum
                # followed by an ordinal must not dominate sentence similarity.
                # The actual target/amount stay untouched in the result.
                query = value
                predicate = value.split(' ', 1)[0]
                if result['action'] == 'accept_order' and re.fullmatch(_ACCEPT, predicate):
                    query = predicate + ' этот заказ'
                elif result['action'] == 'bid_order' and re.fullmatch(_BID, predicate):
                    amount = 'ставку ai' if result.get('price_mode') == 'ai' else f"{result['price']:g} рублей"
                    query = predicate + ' этому заказу ' + amount
                elif result['action'] == 'close':
                    query = 'закрой карточку заказа'
                return {**result, '_semantic_query': query}

        # Advice about a card and opening its details are read-only; the whole
        # explicit reference still goes through the very same entity parser.
        detail = re.fullmatch(r"(?:что (?:там )?(?:в|во|по)|что за|расскажи(?: мне)?(?: подробнее)? (?:о|об|про)|(?:можно|хочу) (?:открыть|увидеть|посмотреть)|покажи(?: мне)? информацию (?:о|об)|дай(?: мне)? подробности(?: о)?) (.+)", text)
        if detail and (selector := _selector(detail[1])) is not None:
            return {**_matched(text, 'open_order', selector=selector), '_semantic_query': 'покажи подробности этого заказа'}
        close = re.fullmatch(r"(?:закрой|сверни|убери) (?:(?:это|текущее) )?(?:окно с (?:подробностями|информацией)(?: (?:о заказе|заказа))?|подробную карточку(?: заказа)?)", text)
        if close:
            return {**_matched(text, 'close'), '_semantic_query': 'закрой карточку заказа'}
        question = re.sub(r"^(?:скажи|подскажи|расскажи|напомни|уточни)(?: мне)? ", "", text)
        simple = self._strict(question) if question != text else None
        if simple is not None and simple.get('action') in {'current_zone', 'trip_info', 'help', 'open_order'}:
            return {**simple, '_semantic_query': question}
        if re.fullmatch(r"(?:в каком районе (?:находится|стоит) (?:моя машина|автомобиль|водитель)|где (?:(?:я|мы) )?(?:нахожусь|находимся)(?: (?:я|мы))?(?: сейчас)?|(?:какой|назови) район (?:моего|нашего) местоположения|наше местоположение)", question):
            return {**_matched(text, 'current_zone'), '_semantic_query': 'в каком мы районе'}
        if re.fullmatch(r"(?:в какой район (?:везу|везем) (?:пассажира|клиента)|где заканчивается (?:эта|текущая) поездка|сколько(?: минут| времени)? (?:еще )?осталось (?:ехать|до (?:конца|завершения)(?: поездки)?)|куда (?:везу|везем) (?:пассажира|клиента))", question):
            return {**_matched(text, 'trip_info'), '_semantic_query': 'сколько осталось до завершения поездки'}
        if re.fullmatch(r"(?:перечисли (?:с чем ты можешь помочь|свои возможности|доступные команды)|чем (?:ты )?можешь помочь|какие (?:у тебя )?(?:возможности|функции))", question):
            return {**_matched(text, 'help'), '_semantic_query': 'что ты умеешь'}
        scroll = re.fullmatch(r"(?:(?:покажи|прокрути|пролистай|листай|можно) )?(?:(?:ленту|список|заказы) )?(ниже|выше|дальше|следующие заказы|предыдущие заказы)(?: (?:по списку|в списке|в ленте))?", text)
        if scroll:
            direction = 'up' if scroll[1] in {'выше', 'предыдущие заказы'} else 'down'
            return {**_matched(text, 'scroll', direction=direction), '_semantic_query': 'листай вверх' if direction == 'up' else 'прокрути список вниз'}
        notifications = re.fullmatch(r"(отключи|выключи|включи|включить|отключить|хочу (?:снова )?получать|начни присылать|присылай|перестань присылать) (?:уведомления|оповещения)(?: о (?:новых )?заказах)?", text)
        if notifications:
            enabled = notifications[1] not in {'отключи', 'выключи', 'отключить', 'перестань присылать'}
            return {**_matched(text, 'notifications', enabled=enabled), '_semantic_query': ('включи' if enabled else 'выключи') + ' уведомления о заказах'}
        return None


@lru_cache(maxsize=1)
def default_ui_router() -> UiCommandRouter:
    return UiCommandRouter()
