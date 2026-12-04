"""Smart offers and the map use the same CSV neighbors and brief speech."""

import pytest

from driver_demand.nearby import nearby_zones, nearest_neighbors
from driver_demand.backend.smart_speech import smart_offer_speech


def test_nearby_includes_origin_and_four_nearest_with_numeric_tie_break():
    distances = {('1', '1'): 0, ('1', '10'): 2, ('1', '2'): 2,
                 ('1', '3'): 1, ('1', '4'): 3, ('1', '5'): 9, ('8', '1'): .1}
    assert nearest_neighbors('1', distances) == [('3', 1), ('2', 2), ('10', 2), ('4', 3)]
    assert nearby_zones('1', distances) == ('1', '3', '2', '10', '4')


def test_missing_origin_or_distances_never_invents_other_nearby_districts():
    assert nearby_zones(None, {}) == ()
    assert nearby_zones('', {}) == ()
    assert nearby_zones('1', {}) == ('1',)
    assert nearby_zones('1', {('2', '1'): 1}) == ('1',)
    assert nearby_zones('1', {('1', '2'): float('nan'), ('1', '3'): -1}) == ('1',)


@pytest.mark.parametrize('pickup_m', [None, 0, 800, 12345])
@pytest.mark.parametrize('profitable', [False, True])
def test_smart_speech_is_short_and_marks_only_profitable_orders(profitable, pickup_m):
    text = smart_offer_speech('48', '46', 250, pickup_m,
                              profitable=profitable, recommended_bid=280)
    assert len(text.split()) <= 10
    assert text.startswith('Выгодный заказ') == profitable
    assert '48 в 46' in text
    assert ('Ставь 280.' in text) == profitable
    assert ('250 рублей' in text) == (not profitable)
    assert ('подача' in text) == (pickup_m is not None)
    if pickup_m is not None:
        assert f'подача {pickup_m} метров' in text


def test_short_speech_retains_fractional_quote_without_invented_pickup():
    assert smart_offer_speech('1', '2', 250.50) == '1 в 2, 250,5 рублей.'


def test_same_zone_speech_keeps_the_local_route_and_bid_without_reading_zone_twice():
    from driver_demand.backend.recorded_speech_semantics import spoken_bid

    text = smart_offer_speech('27', '27', 200, 86, profitable=True, recommended_bid=250.50)
    assert 'внутри района 27' in text and '27 в 27' not in text
    assert 'подача 86 метров' in text
    assert spoken_bid(text, 250.50) == 250.50
    assert spoken_bid(text.split('. Ставь')[0], 250.50) is None
    assert spoken_bid(text.removesuffix('250,5.') + '250', 250.50) is None
