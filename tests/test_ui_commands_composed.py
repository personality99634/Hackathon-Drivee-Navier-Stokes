"""Structural contracts independent of the language model's scores."""
import pytest

from driver_demand.backend.ui_commands import UiCommandRouter
from test_ui_commands import NoEncoder, SemanticEncoder


@pytest.mark.parametrize('text,action,fields', [
    ('Возьми, пожалуйста, второй заказ', 'accept_order', {'selector': {'kind': 'ordinal', 'index': 2, 'profitable': False}}),
    ('Второй выгодный заказ возьми', 'accept_order', {'selector': {'kind': 'ordinal', 'index': 2, 'profitable': True}}),
    ('Можешь принять заказ номер 00042', 'accept_order', {'selector': {'kind': 'id', 'order_id': '00042', 'profitable': False}}),
    ('Хочу взять первый заказ', 'accept_order', {'selector': {'kind': 'ordinal', 'index': 1, 'profitable': False}}),
    ('Давай заберём третий заказ', 'accept_order', {'selector': {'kind': 'ordinal', 'index': 3, 'profitable': False}}),
    ('Предложи 200 рублей первому заказу', 'bid_order', {'price': 200., 'selector': {'kind': 'ordinal', 'index': 1, 'profitable': False}}),
    ('Отправь пассажиру первого заказа ставку 200 рублей', 'bid_order', {'price': 200.}),
    ('Дай второму заказу цену 350 рублей', 'bid_order', {'price': 350.}),
    ('Можешь предложить триста пятьдесят третьему выгодному заказу', 'bid_order', {'price': 350., 'selector': {'kind': 'ordinal', 'index': 3, 'profitable': True}}),
    ('Предложи второму заказу ту цену, которую считает ИИ', 'bid_order', {'price_mode': 'ai'}),
    ('Мы приехали, заверши поездку', 'complete_trip', {}),
    ('Отметь эту поездку выполненной', 'complete_trip', {}),
    ('Закрой поездку', 'complete_trip', {}),
    ('Хочу подробнее посмотреть второй заказ', 'open_order', {'selector': {'kind': 'ordinal', 'index': 2, 'profitable': False}}),
    ('Что там во втором заказе', 'open_order', {'selector': {'kind': 'ordinal', 'index': 2, 'profitable': False}}),
    ('Закрой окно с подробностями заказа', 'close', {}),
    ('Переключи на экран доходов', 'navigate', {'tab': 'income'}),
    ('Покажи следующие заказы', 'scroll', {'direction': 'down'}),
    ('Можно ниже по списку', 'scroll', {'direction': 'down'}),
    ('Отключи оповещения о новых заказах', 'notifications', {'enabled': False}),
    ('Хочу снова получать уведомления о заказах', 'notifications', {'enabled': True}),
    ('В каком районе находится моя машина', 'current_zone', {}),
    ('Скажи, где я нахожусь сейчас', 'current_zone', {}),
    ('В какой район везу пассажира', 'trip_info', {}),
    ('Сколько минут ещё осталось ехать', 'trip_info', {}),
    ('Перечисли, с чем ты можешь помочь', 'help', {}),
])
def test_composed_slots_are_exact_and_original_phrase_is_preserved(text, action, fields):
    result = UiCommandRouter(SemanticEncoder(action)).route(text)
    assert result['status'] == 'matched', result
    assert result['action'] == action
    assert result['text'] == text
    for key, value in fields.items():
        assert result[key] == value


@pytest.mark.parametrize('text', [
    'Если можно можешь принять второй заказ', 'Можешь не принять второй заказ',
    'Можешь принять второй или третий заказ', 'Хочу взять первый и второй заказы',
    'Хочу взять первый заказ завтра', 'Второй заказ возьми если выгодно',
    'Пассажир сказал можешь принять второй заказ', 'Я мог бы принять второй заказ',
    'Ты уже взял второй заказ', 'Дай второму заказу цену 300 или 350 рублей',
    'Мы приехали заверши поездку и прими следующую',
    'Хочу взять самый выгодный заказ', 'Можешь принять неизвестный заказ',
    'Можешь предложить второму заказу 200 50', 'Предложи пассажиру номер 001 300 рублей',
    'Предложи второму заказу рекомендованную ставку 300',
    'Предложи второму заказу 200 рублей с дополнительными 50 рублями',
    'Можешь предложить этому заказу ту цену которую считает ИИ плюс 50',
])
def test_indirect_language_does_not_drop_condition_negation_target_or_amount(text):
    for action in ('accept_order', 'bid_order', 'complete_trip', 'assistant'):
        result = UiCommandRouter(SemanticEncoder(action)).route(text)
        assert result['status'] == 'clarify', (text, result)
        assert 'action' not in result


@pytest.mark.parametrize('text,kind,extra', [
    ('Какую цену предложить второму заказу?', 'ordinal', {'index': 2, 'profitable': False}),
    ('Какую ставку предложить первому выгодному заказу?', 'ordinal', {'index': 1, 'profitable': True}),
    ('Какую цену предложить заказу номер 001?', 'id', {'order_id': '001', 'profitable': False}),
    ('Какую ставку предложить этому заказу?', 'current', {'profitable': False}),
    ('Ставка AI для выбранного заказа', 'current', {'profitable': False}),
])
def test_advice_metadata_preserves_explicit_reference_without_authorizing_mutation(text, kind, extra):
    result = UiCommandRouter(NoEncoder()).route(text)
    assert result['status'] == 'assistant', result
    assert 'action' not in result
    assert result['text'] == text
    assert result['selector'] == {'kind': kind, **extra}


@pytest.mark.parametrize('text', [
    'Какую цену предложить первому и второму заказу?',
    'Какую цену предложить первому неизвестному заказу?',
    'Какую цену предложить заказу номер 001 или заказу номер 002?',
])
def test_advice_never_silently_substitutes_current_card_for_ambiguous_reference(text):
    result = UiCommandRouter(SemanticEncoder('assistant')).route(text)
    assert result['status'] == 'clarify', result


@pytest.mark.parametrize('text', [
    'Где лучше ждать заказы?', 'Когда лучше работать в первой половине дня?',
    'Покажи выгодные заказы', 'Сколько заказов я сделал?',
])
def test_generic_order_words_and_time_ordinals_do_not_require_selected_card(text):
    result = UiCommandRouter(SemanticEncoder('assistant')).route(text)
    assert result['status'] == 'assistant', result
    assert 'selector' not in result


def test_malformed_explicit_id_is_not_silently_replaced_by_selected_card():
    result = UiCommandRouter(SemanticEncoder('assistant')).route('Какую цену предложить заказу номер 123456789012345678901?')
    assert result['status'] == 'clarify', result


@pytest.mark.parametrize('text', [
    'Можешь принять второй заказ', 'Второй заказ возьми',
    'Хочу взять первый выгодный заказ', 'Мы приехали заверши поездку',
])
def test_new_indirect_mutations_still_require_model_agreement(text):
    result = UiCommandRouter(SemanticEncoder('unsupported')).route(text)
    assert result['status'] == 'clarify', result


@pytest.mark.parametrize('text', [
    'На какое время запланировать работу завтра',
    'Помоги выбрать начало и конец рабочей смены',
    'Я уже утомился не пора ли остановиться',
    'Посчитай количество выполненных поездок и мой доход',
    'Что взять чтобы заработать получше',
    'Может пора выпить кофе и размяться',
    'Машина простаивает',
])
def test_read_only_questions_may_have_times_or_conjunctions(text):
    result = UiCommandRouter(SemanticEncoder('assistant')).route(text)
    assert result['status'] == 'assistant', result
    assert 'action' not in result
