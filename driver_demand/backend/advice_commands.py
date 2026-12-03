"""Complete read-only feature names shared by city and recorded routing.

This catalogue is a deterministic shortcut, not model training. Full matches
never remove extra instructions, conditions, negations, targets or prices.
"""

from __future__ import annotations

import re


AI_REFERENCE = r"(?:ai|аи|ай|эй ай|ии|искусственного интеллекта|помощника|нейросети)"


def explicit_advice_action(text: str) -> str | None:
    clean = " ".join(text.lower().replace("ё", "е").split()).rstrip(" .!?;")
    prefix = r"(?:(?:покажи|найди|подскажи|посоветуй|скажи)(?: мне)? )?"
    patterns = (
        ("after_dropoff", r"(?:(?:(?:выгодный|лучший) район|(?:выгодные|лучшие) районы) |куда (?:ехать |поехать )?)?после (?:высадки(?: пассажира)?|поездки|доставки)"),
        ("waiting_zone", r"(?:(?:выгодный|лучший|прибыльный) район|(?:выгодные|лучшие|прибыльные) районы|район ожидания)(?: (?:поблизости|рядом|сейчас|для ожидания))?"),
        ("orders", r"(?:выгодн(?:ый заказ|ые заказы)|прибыльн(?:ый заказ|ые заказы))(?: (?:поблизости|рядом|сейчас|в районе|из ленты))?"),
        ("shift_plan", r"план (?:моей |рабочей |моей рабочей )?смены"),
        ("shift_plan", r"когда (?:мне )?(?:выйти(?: на линию)?|начать(?: смену| работу)?) и (?:когда |во сколько )?(?:закончить|заканчивать)(?: смену| работу)?"),
        ("bid", rf"(?:ставка(?: {AI_REFERENCE})?|(?:{AI_REFERENCE}|рекомендуемая|оптимальная) ставка|цена заказа)(?: для (?:этого|выбранного) заказа)?"),
        ("break", r"(?:перерыв|отдых)"),
        ("daily_report", r"(?:итог(?:и)? (?:дня|смены)|отчет (?:за|по доходам за) (?:день|смену))"),
    )
    for action, pattern in patterns:
        if re.fullmatch(prefix + pattern, clean):
            return action
    return None
