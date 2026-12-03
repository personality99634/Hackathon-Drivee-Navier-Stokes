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
    ),
    "bid_order": (
        "Предложи первому выгодному заказу двести рублей", "Поставь на этот заказ триста рублей",
        "Отправь пассажиру первого заказа ставку двести рублей", "Предложи этому заказу ставку AI",
    ),
    "complete_trip": (
        "Заверши текущую поездку", "Закончить поездку", "Отметь поездку завершенной",
        "Закончи текущий заказ", "Поставь отметку о завершении поездки",
    ),
    "skip_trip": (
        "Пропусти время текущей поездки", "Скипни поездку", "Перемотай поездку до смарт уведомления",
    ),
    "open_order": (
        "Открой первый заказ", "Покажи подробности второго выгодного заказа",
        "Разверни карточку этого заказа", "Дай посмотреть первый заказ",
    ),
    "close": ("Закрой карточку заказа", "Сверни это окно", "Вернись к списку заказов"),
    "navigate": (
        "Открой ленту заказов", "Переключись на вкладку доходы", "Покажи выбор района",
        "Открой вкладку приоритет", "Покажи оплату",
    ),
    "scroll": ("Прокрути список вниз", "Листай вверх", "Покажи заказы ниже в списке"),
    "notifications": ("Включи уведомления о заказах", "Выключи уведомления", "Поставь статус свободен"),
    "current_zone": (
        "В каком мы районе?", "Где я сейчас нахожусь?", "Назови мой текущий район",
        "Какой сейчас у водителя район?", "Подскажи наше местоположение",
    ),
    "trip_info": (
        "Расскажи о текущей поездке", "Сколько осталось до завершения поездки?",
        "Куда мы сейчас едем?", "Назови адрес назначения текущего заказа", "Назови район высадки текущего заказа",
    ),
    "help": ("Что ты умеешь?", "Какие голосовые команды доступны?", "Как управлять приложением голосом?"),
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
_ORDER_WORD = r"(?:заказ(?:а|у|ом|е|ы|ов)?|заявк(?:а|у|и|е|ой)|предложени(?:е|я|ю|ем))"
_CURRENT_WORD = r"(?:этот|этого|этому|эту|этой|это|текущ(?:ий|его|ему|ую|ей)|открыт(?:ый|ого|ому|ую|ой)|выбранн(?:ый|ого|ому|ую|ой)|его|ее)"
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
    section = re.fullmatch(r"(?:(\S+) )?(?:вкладку|раздел)(?: (.+))?", tail)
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
            return _clarify(text, "conflicting_tab", "Номер и название вкладки не совпадают. Назовите вкладку.")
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


def _clarify(text: str, reason: str, message: str = "Повторите одну команду: например, «прими первый заказ».") -> dict:
    return {"status": "clarify", "text": text, "reason": reason, "message": message}


def _matched(text: str, action: str, **fields) -> dict:
    return {"status": "matched", "text": text, "action": action, "method": "strict_grammar", **fields}


def _selector(text: str) -> dict | None:
    """Consume the whole reference; unparsed qualifiers must never disappear."""
    text = text.strip()
    # Observed noun-only ASR errors. Never fuzzy-correct an action, number,
    # price or negation, and never drop an unknown word from the reference.
    text = re.sub(r"\b(?:закза|зака)\b", "заказ", text)
    text = re.sub(r"^(?:на|по|к|для|у) ", "", text)
    text = re.sub(r"^(?:карточк[ауи]|подробности|подробностям|детали|деталям|информацию о) ", "", text)
    text = re.sub(r" (?:из|в) (?:списка|списке|ленты|ленте)$", "", text)
    text = re.sub(r" по счету\b", "", text)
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


class UiCommandRouter:
    """Pure intent and entity parser. One process shares encoder and cached vectors."""

    def __init__(self, encoder=None, *, min_similarity: float = .60, min_margin: float = .025):
        self.encoder = encoder if encoder is not None else default_router().encoder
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
        clean = re.sub(r"^пожалуйста\s+|\s+пожалуйста$", "", clean)
        clean = " ".join(clean.split())
        # Explicit joint imperatives are commands, unlike narrative 'я принимаю'.
        joint = {
            "примем": "прими", "возьмем": "возьми", "предложим": "предложи",
            "поставим": "поставь", "завершим": "заверши", "закончим": "закончи",
            "откроем": "открой", "закроем": "закрой",
        }
        for verb, imperative in joint.items():
            clean = re.sub(rf"^давай(?:те)? {verb}\b", imperative, clean)
        clean = re.sub(r"^поездка закончена (заверши) (?:ее|поездку)$", r"\1 поездку", clean)
        if not clean:
            return _clarify(clean, "empty_command")
        if explicit_advice_action(clean) is not None:
            return {"status": "assistant", "text": clean}
        if _advice(clean) and not re.search(_ACTION_WORDS, clean):
            return {"status": "assistant", "text": clean}
        # Forecast questions can legitimately contain 'or', 'tomorrow', 'not'
        # and two time bounds. Do not apply mutation guards to that old read-only
        # route. An explicit UI imperative anywhere prevents this exception.
        advice_candidate = re.match(r"(?:оцени|сравни|подбери|посоветуй|планирую|во сколько|в какое время|где |когда |после |мне |продолжать |сколько поставить)", clean)
        advice_guard_conflict = re.search(_NEGATIVE + "|" + _CONDITIONAL + r"|\bи\b", clean)
        if advice_candidate and advice_guard_conflict and not re.search(_UI_IMPERATIVE, clean):
            try:
                semantic = self._semantic(clean)
            except (EmbeddingUnavailable, RuntimeError, ValueError):
                semantic = None
            if semantic is not None and semantic["action"] == "assistant":
                return {"status": "assistant", "text": clean, "semantic": semantic}
        if re.search(_NEGATIVE, clean) or re.search(_CONDITIONAL, clean):
            return _clarify(clean, "negated_or_conditional")
        # A decimal comma and a numeric ordinal hyphen are data, not conjunctions.
        if re.search(r"(?:[+−–]|(?<!\d)-)|\b(?:затем|потом|одновременно)\b|\bи (?!\w+ копе[йе])", clean):
            return _clarify(clean, "multiple_or_unsafe_command")
        if len(re.findall(_ACTION_WORDS, clean)) > 1:
            return _clarify(clean, "multiple_commands")
        exact = self._strict(clean)
        if exact is not None:
            return exact
        if _advice(clean):
            return {"status": "assistant", "text": clean}
        # Only these explicit imperative aliases can authorize semantic mutations.
        guarded = self._guarded(clean)
        try:
            semantic = self._semantic(clean)
        except (EmbeddingUnavailable, RuntimeError, ValueError):
            # The existing assistant exposes its own model availability message.
            return _clarify(clean, "semantic_unavailable", "Не удалось понять команду. Скажите, например, «прими первый заказ».")
        if guarded is not None:
            # Read-only detail/location requests have closely related advice
            # neighbours. Their explicit full grammar allows a smaller margin.
            margin = .01 if guarded["action"] in {"open_order", "current_zone", "trip_info"} else self.min_margin
            agreement = semantic["score"] >= self.min_similarity and semantic["margin"] >= margin
            if agreement and semantic["action"] == guarded["action"]:
                return {**guarded, "method": "semantic_guarded", "semantic": {**semantic, "matched": True, "required_margin": margin}}
            return {**_clarify(clean, "semantic_disagreement"), "semantic": semantic}
        if semantic["action"] == "assistant":
            return {"status": "assistant", "text": clean, "semantic": semantic}
        return {**_clarify(clean, "ambiguous_or_unsupported"), "semantic": semantic}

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
            return _matched(text, "accept_order", selector=selector) if selector else _clarify(text, "missing_or_ambiguous_target", "Уточните номер заказа в ленте: например, «прими второй заказ».")
        bid = re.fullmatch(rf"{_BID}(?: (?:мне )?(.*))?", text)
        if bid and not text.startswith("поставь отметку "):
            parts = _bid_parts(bid[1] or "")
            return _matched(text, "bid_order", **parts) if parts else _clarify(text, "invalid_price_or_target", "Назовите заказ и одну сумму: например, «предложи первому заказу 200 рублей».")
        reversed_bid = re.fullmatch(rf"(.+?) ({_BID}) (.+)", text)
        if reversed_bid and _selector(reversed_bid[1]) is not None:
            parts = _bid_parts(reversed_bid[1] + " " + reversed_bid[3])
            return _matched(text, "bid_order", **parts) if parts else _clarify(text, "invalid_price_or_target")
        if re.fullmatch(r"(?:закрой|закрыть|сверни|убери)(?: (?:это |эту |текущую )?(?:окно|карточку|карточку заказа|подробности))?|назад|вернись(?: к списку заказов| в ленту)?", text):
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


@lru_cache(maxsize=1)
def default_ui_router() -> UiCommandRouter:
    return UiCommandRouter()
