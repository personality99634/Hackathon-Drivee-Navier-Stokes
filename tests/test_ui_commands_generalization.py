"""Development tests for independently composable grammar and semantic slots.

These are not the withheld user-phrasing benchmark. Fake semantic labels let
these tests verify authorization independently of sentence-model similarity.
"""
import pytest

from driver_demand.backend.ui_commands import UiCommandRouter
from test_ui_commands import SemanticEncoder


@pytest.mark.parametrize('verb', ['Примите', 'Возьмите', 'Забронируйте'])
@pytest.mark.parametrize('target,index', [
    ('первый заказ', 1), ('вторую заявку', 2), ('третье предложение', 3),
    ('четвертый заказ', 4), ('пятую заявку', 5),
])
@pytest.mark.parametrize('frame', ['{verb}, будь добр, {target}', '{target} {verb}'])
def test_predicate_and_complete_reference_compose_across_forms(verb, target, index, frame):
    result = UiCommandRouter(SemanticEncoder('accept_order')).route(frame.format(verb=verb, target=target))
    assert result['status'] == 'matched', result
    assert result['action'] == 'accept_order'
    assert result['selector'] == {'kind': 'ordinal', 'index': index, 'profitable': False}


@pytest.mark.parametrize('text,action,fields', [
    ('Я уже высадил пассажира, закрывай поездку', 'complete_trip', {}),
    ('Текущую поездку закончите', 'complete_trip', {}),
    ('Можно тебя попросить принять второй заказ', 'accept_order', {'selector': {'kind': 'ordinal', 'index': 2, 'profitable': False}}),
    ('Определи мой район прямо сейчас', 'current_zone', {}),
    ('Как называется район где стоит моя машина', 'current_zone', {}),
    ('Мне долго еще ехать до пункта Б', 'trip_info', {}),
    ('Много ли времени еще осталось до конца маршрута', 'trip_info', {}),
    ('Убери с экрана подробную карточку', 'close', {}),
    ('Можешь свернуть эти подробности', 'close', {}),
    ('Хочу прочитать информацию по той следующей заявке', 'open_order', {'selector': {'kind': 'next', 'profitable': False}}),
    ('Что написано во второй карточке', 'open_order', {'selector': {'kind': 'ordinal', 'index': 2, 'profitable': False}}),
    ('Перенеси меня в раздел с моими доходами', 'navigate', {'tab': 'income'}),
    ('Мне нужна страница оплаты', 'navigate', {'tab': 'payment'}),
    ('В списке хочу увидеть то что ниже', 'scroll', {'direction': 'down'}),
    ('Сдвинь список немного вверх', 'scroll', {'direction': 'up'}),
    ('Останови получение уведомлений о заказах', 'notifications', {'enabled': False}),
    ('Возобнови получение уведомлений о заказах', 'notifications', {'enabled': True}),
    ('Поставь уведомления на паузу', 'notifications', {'enabled': False}),
    ('Переведи меня в состояние свободен', 'notifications', {'enabled': True}),
])
def test_semantic_intent_keeps_independent_explicit_ui_slots(text, action, fields):
    result = UiCommandRouter(SemanticEncoder(action)).route(text)
    assert result['status'] == 'matched', result
    assert result['action'] == action
    for key, value in fields.items():
        assert result[key] == value, result
    denied = UiCommandRouter(SemanticEncoder('unsupported')).route(text)
    assert denied['status'] == 'clarify', denied


@pytest.mark.parametrize('action,text', [
    ('accept_order', 'Вы возьмите заказ номер 12'),  # unknown actor/request prefix
    ('accept_order', 'Возьмите второй заказ за сто либо двести рублей'),
    ('accept_order', 'Забронируйте первый заказ и второй'),
    ('accept_order', 'Если мы приехали примите второй заказ'),
    ('accept_order', 'Примите заказы'),
    ('accept_order', 'Прими заявки'),
    ('accept_order', 'Прими предложения'),
    ('accept_order', 'Примите карточки'),
    ('complete_trip', 'Отметь текущий заказ'),
    ('complete_trip', 'Пометь мою поездку'),
    ('complete_trip', 'Пассажир попросил закрыть поездку'),
    ('complete_trip', 'Мы скоро приедем закрывайте поездку'),
    ('complete_trip', 'Я высадил пассажира если успел заверши поездку'),
    ('complete_trip', 'Закрой карточку и поездку'),
    ('open_order', 'Открой текущий следующий заказ'),
    ('open_order', 'Покажи информацию по второй карточке в районе 12'),
    ('open_order', 'Покажи мне вторую неизвестную карточку'),
    ('navigate', 'Перенеси меня на первую вкладку доходы'),
    ('navigate', 'Перенеси меня на вкладку доходы оплаты'),
    ('scroll', 'Пролистай список вверх вниз'),
    ('scroll', 'Пролистай до пятого заказа'),
    ('notifications', 'Включи и отключи уведомления'),
    ('notifications', 'Не выключай уведомления'),
    ('notifications', 'Может отключи уведомления'),
    ('notifications', 'Уведомления приходили'),
    ('current_zone', 'В каком районе находится заказ номер 001'),
    ('trip_info', 'Сколько ехать по третьему заказу'),
])
def test_confident_model_does_not_invent_or_override_ui_slots(action, text):
    result = UiCommandRouter(SemanticEncoder(action)).route(text)
    assert result['status'] == 'clarify', result
    assert 'action' not in result


@pytest.mark.parametrize('text', [
    'Есть ли смысл продолжать или лучше отдохнуть',
    'Может стоит немного размяться',
    'Не слишком ли долго я нахожусь за рулем',
])
def test_supported_read_only_semantics_does_not_require_topic_keyword(text):
    result = UiCommandRouter(SemanticEncoder('assistant')).route(text)
    assert result['status'] == 'assistant', result
    assert 'action' not in result


class AdvisorStub:
    def __init__(self, status='matched', action='daily_report'):
        self.status, self.action, self.calls = status, action, []

    def route(self, text):
        self.calls.append(text)
        return {'status': self.status, 'action': self.action if self.status == 'matched' else None}


def test_report_cannot_close_a_card_without_explicit_closing_predicate():
    # This phrase was disclosed as an independent safety failure; it is now
    # a regression case, never counted as a new unseen success.
    text = 'Подсчитай выручку по завершённым за смену заказам.'
    advisor = AdvisorStub()
    result = UiCommandRouter(SemanticEncoder('close'), advice_router=advisor).route(text)
    assert result['status'] == 'assistant', result
    assert result['text'] == text
    assert 'action' not in result
    # A complete feature-name shortcut may answer without model inference.
    # If the advisor is needed, it must receive the original utterance.
    assert all(call == text for call in advisor.calls)
    denied = UiCommandRouter(SemanticEncoder('close'), advice_router=AdvisorStub('ambiguous')).route(
        'Подсчитай общую выручку')
    assert denied['status'] == 'clarify', denied


@pytest.mark.parametrize('text', [
    'Разумно ли взять вторую заявку',
    'Имеет ли смысл принять этот заказ',
    'Подсчитай сколько заказов взял и сколько денег получил',
    'Покажи сколько было принятых заказов и сколько я заработал',
])
def test_evaluation_or_compound_statistic_remains_read_only(text):
    result = UiCommandRouter(SemanticEncoder('assistant')).route(text)
    assert result['status'] == 'assistant', result
    assert 'action' not in result


@pytest.mark.parametrize('text', [
    'Хочу взять первый заказ', 'Если выгодно возьми второй заказ',
    'Сколько заработал и прими второй заказ', 'Не закрывай карточку',
    'Сказал ему принять первый заказ',
])
def test_advisor_fallback_cannot_bypass_an_actual_mutation_or_negated_ui_request(text):
    advisor = AdvisorStub()
    result = UiCommandRouter(SemanticEncoder('close'), advice_router=advisor).route(text)
    assert result['status'] == 'clarify', result
    assert not advisor.calls


def test_no_production_advisor_is_loaded_for_custom_encoder():
    router = UiCommandRouter(SemanticEncoder('close'))
    assert router.advice_router is None
    assert router.route('Подсчитай общую выручку')['status'] == 'clarify'
