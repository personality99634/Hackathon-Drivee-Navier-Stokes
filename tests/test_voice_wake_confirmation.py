"""Driver-observed ASR variants and provisional/confirmed wake ownership."""
import pytest

from driver_demand.backend.voice import direct_wake_span
from test_voice import PCM, session


@pytest.mark.parametrize('address', [
    'Эй, трайви', 'Эй, трайве', 'Эй, трейви', 'Эй, трайби', 'Эй, трайди',
    'Эйдрайве', 'ЭЙТРАЙВИ',
])
def test_observed_complete_addresses_open_one_final_command(address):
    manager, sid, _ = session([(False, address), (True, address),
                               (False, ''), (True, 'Открой следующий заказ'),
                               (True, 'возьми второй заказ')])
    try:
        candidate = manager.feed(sid, '23357', 0, PCM)
        assert candidate['wake_provisional'] and not candidate['wake_confirmed']
        assert candidate['command'] is None
        confirmed = manager.feed(sid, '23357', 1, PCM)
        assert confirmed['wake_confirmed'] and not confirmed['wake_provisional']
        assert manager.feed(sid, '23357', 2, PCM)['wake_confirmed']
        final = manager.feed(sid, '23357', 3, PCM)
        assert final['command'] == 'Открой следующий заказ'
        assert not final['wake_confirmed'] and not final['wake_provisional']
        assert manager.feed(sid, '23357', 4, PCM)['command'] is None
    finally:
        manager.shutdown()


@pytest.mark.parametrize('phrase', [
    'трайви возьми второй заказ', 'трейви открой следующий заказ',
    'эй трейлер возьми второй заказ', 'эй трамвай прими заказ',
    'эй трайвист заверши поездку', 'эйдрайвер прими заказ',
    'не эй трайви бери', 'он сказал эй трейви возьми заказ',
    'если услышишь эй трайби возьми второй заказ', '«Эй, трайди» возьми второй заказ',
])
def test_variants_do_not_broaden_activation_to_missing_address_or_reported_speech(phrase):
    assert direct_wake_span(phrase) is None
    manager, sid, _ = session([(False, phrase), (True, phrase), (True, 'прими второй заказ')])
    try:
        for i in range(3):
            result = manager.feed(sid, '23357', i, PCM)
            assert not result['wake_confirmed'] and result['command'] is None
    finally:
        manager.shutdown()


def test_revised_preview_never_becomes_confirmed_and_cannot_authorize_next_phrase():
    manager, sid, _ = session([(False, 'эй драйви'), (True, 'эй водитель'), (True, 'возьми второй заказ')])
    try:
        assert manager.feed(sid, '23357', 0, PCM)['wake_provisional']
        rejected = manager.feed(sid, '23357', 1, PCM)
        assert not rejected['wake_confirmed'] and not rejected['wake_provisional']
        assert rejected['state'] == 'waiting_wake'
        assert manager.feed(sid, '23357', 2, PCM)['command'] is None
    finally:
        manager.shutdown()


def test_confirmation_and_repeated_address_start_fresh_bounded_command_window():
    now = [10.0]
    manager, sid, _ = session([(False, 'эй драйви'), (True, 'эй драйви'),
                               (True, 'эй драйви'), (True, 'возьми второй заказ')],
                              clock=lambda: now[0])
    try:
        manager.feed(sid, '23357', 0, PCM)
        now[0] += 3
        assert manager.feed(sid, '23357', 1, PCM)['wake_confirmed']
        now[0] += 13
        assert manager.feed(sid, '23357', 2, PCM)['wake_confirmed']
        now[0] += 3
        assert manager.feed(sid, '23357', 3, PCM)['command'] == 'возьми второй заказ'
    finally:
        manager.shutdown()


def test_confirmed_gate_still_expires_without_a_new_address():
    now = [10.0]
    manager, sid, _ = session([(True, 'эй трайви'), (True, 'возьми второй заказ')], clock=lambda: now[0])
    try:
        assert manager.feed(sid, '23357', 0, PCM)['wake_confirmed']
        now[0] += 16
        result = manager.feed(sid, '23357', 1, PCM)
        assert result['reason'] == 'timeout' and result['command'] is None
        assert not result['wake_confirmed'] and not result['wake_provisional']
    finally:
        manager.shutdown()


@pytest.mark.parametrize('final', [False, True])
def test_fresh_address_after_expiry_does_not_inherit_timeout_reason(final):
    now = [10.0]
    manager, sid, _ = session([(True, 'эй драйви'), (final, 'эй трайви')], clock=lambda: now[0])
    try:
        assert manager.feed(sid, '23357', 0, PCM)['wake_confirmed']
        now[0] += 16
        result = manager.feed(sid, '23357', 1, PCM)
        assert result.get('reason') is None
        assert result['state'] == 'listening' and result['command'] is None
        assert result['wake_confirmed'] is final
        assert result['wake_provisional'] is not final
    finally:
        manager.shutdown()


def test_variant_and_one_breath_command_preserve_amount_ordinal_and_negation():
    phrase = 'Эй, трайви, не ставь 350,50 на второй выгодный заказ'
    manager, sid, _ = session([(True, phrase)])
    try:
        result = manager.feed(sid, '23357', 0, PCM)
        assert result['command'] == 'не ставь 350,50 на второй выгодный заказ'
        assert result['recognized_text'] == phrase
    finally:
        manager.shutdown()
