"""Brief smart offers, preserving the route, exact quote and known pickup."""


def smart_offer_speech(from_zone, to_zone, price, pickup_m=None, *, profitable=False, recommended_bid=None):
    amount = recommended_bid if profitable and recommended_bid is not None else price
    number = format(float(amount), '.2f').rstrip('0').rstrip('.').replace('.', ',')
    route = f'{from_zone} в {to_zone}' if str(from_zone) != str(to_zone) else f'внутри района {from_zone}'
    pickup = f', подача {round(pickup_m)} метров' if pickup_m is not None else ''
    if profitable:
        # A separate, complete bid clause keeps interrupted-speech attribution
        # precise. "Ставь" makes the amount unambiguously a bid in rubles.
        return f'Выгодный заказ: {route}{pickup}. Ставь {number}.'
    return f'{route[:1].upper() + route[1:]}, {number} рублей{pickup}.'
