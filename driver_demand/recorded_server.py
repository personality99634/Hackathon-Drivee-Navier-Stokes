"""Standalone 1x recorded-shift server; deliberately never opens the city database."""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import asynccontextmanager
from datetime import datetime
import csv
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import threading
import time
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .backend.recorded_assistant import RecordedAssistant
from .backend.recorded_shift import RecordedShift, RecordedShiftRuntime, RecordedShiftError
from .backend.recorded_tts import RecordedSpeechSynthesizer
from .backend.recorded_voice import RecordedVoiceCapture, RecordedVoiceSessions
from .backend.recorded_trip_logs import install_recorded_trip_tracing, trace_result
from .backend.recorded_storage import outside_recording, recorded_output
from .backend.trip_logs import ClientTripEvents
from .backend.voice import VoiceSessions, VoiceSessionRequest, MAX_CHUNK_BYTES
from .backend.voice_recognition import create_recognizer_factory
from .backend.profitability import ProfitabilityModel
from .city_map import build_layout
from .data import DataError
from .demo_assets import default_apk_path


ROOT = Path(__file__).resolve().parents[1]


class ColdProfitability:
    """Replay earlier recordings without borrowing model knowledge from their future."""
    manifest = {'model_id': None, 'status': 'no_past_checkpoint',
                'warning': 'Для этой даты нет ранней модели: выгодность неизвестна, авто-рекомендации отключены.'}

    def predict(self, order, context, *, at):
        return {'probability': None, 'profitable': False, 'profitability_known': False,
                'recommended_bid': order.get('recommended_price') or order['passenger_price'],
                'estimated_gross_per_hour': None, 'model_id': None,
                'bid_source': 'known_csv_price', 'label_provenance': 'unavailable'}


def select_model(root, start):
    candidates = []
    for path in Path(root).glob('*/manifest.json'):
        manifest = json.loads(path.read_text(encoding='utf-8'))
        if datetime.fromisoformat(manifest['max_train_ts']) < datetime.fromisoformat(start):
            candidates.append((manifest['max_train_ts'], path.parent))
    if not candidates:
        return ColdProfitability()
    return ProfitabilityModel(max(candidates)[1])


def create_recorded_app(folder, *, shift_id=None, pairing_code='drivee', admin_key=None,
                        models=None, output=None, model=None, synthesizer=None,
                        recognizer_factory=None, runtime=None, warmup=True, feed_order='profitable_first'):
    if feed_order not in {'profitable_first', 'recorded_exact'}:
        raise ValueError('Unknown feed_order')
    output = recorded_output(folder, output or ROOT/'runs/recorded-shifts')
    recording = RecordedShift.from_folder(folder, shift_id=shift_id) if runtime is None else None
    runtime = runtime or RecordedShiftRuntime(recording)
    meta = runtime.metadata
    model = model or select_model(models or ROOT/'artifacts/profitability-v1', meta['start_at'])
    synthesizer = synthesizer or RecordedSpeechSynthesizer(output/'audio-cache')
    assistant = RecordedAssistant(runtime, model, synthesizer, output, feed_order=feed_order)
    factory = recognizer_factory or create_recognizer_factory()
    def reply_context(driver, identity):
        try:
            return assistant.reply_context(driver, identity)
        except RecordedShiftError as exc:
            raise HTTPException(409, str(exc)) from exc
    sessions = RecordedVoiceSessions(factory, smart_offer_validator=reply_context)
    capture = RecordedVoiceCapture(sessions, assistant)
    prepared = {'ready': not warmup, 'error': None}
    tokens, clients = {}, {}
    auth_lock = threading.RLock()
    stop = threading.Event()
    admin_key = admin_key or secrets.token_urlsafe(36)
    layout = None

    def worker():
        try:
            if warmup:
                if not hasattr(factory, 'warmup'):
                    raise DataError('Для журнала времени речи установите GigaAM и Silero: scripts/setup_voice.py.')
                factory.warmup()
                assistant.router.warmup()
                synthesizer.warmup()
            prepared['ready'] = True
        except Exception as exc:
            prepared['error'] = str(getattr(exc, 'detail', exc))
            return
        while not stop.wait(.1):
            try:
                if runtime.snapshot()['status'] == 'finished':
                    capture.finish_run()
                else:
                    capture.tick()
                assistant.tick()
                assistant.error = None
            except Exception as exc:
                assistant.error = str(exc)

    @asynccontextmanager
    async def lifespan(app):
        thread = threading.Thread(target=worker, name='recorded-assistant', daemon=True)
        thread.start()
        yield
        stop.set()
        thread.join(timeout=2)
        capture.shutdown()
        synthesizer.close()

    app = FastAPI(title='Drivee — запись смены 1×', lifespan=lifespan)
    app.state.recorded = assistant
    app.state.voice_sessions = sessions

    @app.exception_handler(RecordedShiftError)
    async def recording_error(request, exc):
        return JSONResponse(status_code=409, content={'detail': str(exc)})

    def clock(payload):
        return dict(payload, server_epoch_ms=time.time()*1000)

    def driver(authorization: str = Header(default='')):
        kind, _, token = authorization.partition(' ')
        with auth_lock:
            if kind.lower() != 'bearer' or token not in tokens:
                raise HTTPException(401, 'Подключитесь к серверу записи смены.')
            value = tokens[token]
            clients[value] = time.time()
        return value

    def admin(x_admin_key: str = Header(default='')):
        if not hmac.compare_digest(x_admin_key, admin_key):
            raise HTTPException(403, 'Неверный ключ панели.')

    trip_logs = install_recorded_trip_tracing(app, assistant, output, driver)

    def session_payload():
        with assistant.lock:
            return clock(assistant.session())

    @app.get('/health')
    def health():
        return clock({'status': 'ok', 'mode': 'recorded_shift', **prepared,
                      'voice': factory.status() if hasattr(factory, 'status') else {'ready': prepared['ready']}})

    @app.get('/demo/app.apk', include_in_schema=False)
    def download_apk():
        path = default_apk_path(ROOT)
        if not path.is_file():
            raise HTTPException(404, 'APK ещё не собран. Используйте downloads/driver-ai-demo.apk после сборки.')
        return FileResponse(path, media_type='application/vnd.android.package-archive', filename='driver-ai-demo.apk')

    @app.get('/', response_class=HTMLResponse, include_in_schema=False)
    def landing():
        return '''<!doctype html><html lang="ru"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Drivee — записанная смена</title>
        <body style="background:#383D49;color:#eef3fa;font:18px system-ui;max-width:680px;margin:48px auto;padding:24px">
        <h1>Записанная смена</h1><p>Установите приложение Android и укажите адрес этой страницы
        в настройках подключения. Код подключения показан во вкладке «Подключение» панели сервера.</p>
        <p>Номер водителя вводить не нужно: он берётся из CSV выбранной смены.</p>
        <p><a style="color:#40BEF6" href="/demo/app.apk">Скачать Android-приложение</a></p></body></html>'''

    @app.post('/demo/connect')
    def connect(body: dict):
        if not hmac.compare_digest(str(body.get('pairing_code', '')), pairing_code):
            raise HTTPException(401, 'Неверный код подключения.')
        # One recorded driver, one active client: multiple phones must not speak
        # the same evaluation phrase simultaneously.
        token = secrets.token_urlsafe(36)
        with auth_lock:
            capture.retire_driver(meta['driver_id'], owner=token)
            tokens.clear()
            tokens[token] = meta['driver_id']
            clients[meta['driver_id']] = time.time()
        return clock({'access_token': token, 'token_type': 'bearer', 'session': session_payload(),
                      'driver_id': meta['driver_id']})

    @app.get('/demo/session')
    def session(current=Depends(driver)):
        return session_payload()

    @app.get('/demo/trip-state')
    def trip_state(current=Depends(driver)):
        return clock(assistant.trip_snapshot())

    @app.get('/demo/orders')
    def orders(current=Depends(driver)):
        with assistant.lock:
            state = runtime.snapshot()
            displayed = assistant.feed_orders(state)
            assistant.prime(displayed, state)
            cards = [assistant.card(o, state) for o in displayed]
            if feed_order == 'profitable_first':
                # Stable presentation only: replay events and source CSV stay intact.
                cards.sort(key=lambda card: not card['profitable'])
            return clock({'orders': cards,
                          'snapshot_id': assistant.issue_feed_view(state, cards), 'run_id': state['run_id'],
                          'simulated_at': state['simulated_at'], 'sort': feed_order,
                          'available_count': len(cards), 'simulation': True,
                          'presentation': 'feed_and_active_notifications' if feed_order == 'profitable_first' else 'recorded_feed'})

    @app.get('/demo/recorded/notifications')
    def recorded_notifications(current=Depends(driver)):
        with assistant.lock:
            state = runtime.snapshot()
            return clock({'notifications': [dict(n, order=assistant.card(assistant._notice_order(n), state))
                          for n in state['notifications']],
                          'run_id': state['run_id'], 'simulated_at': state['simulated_at']})

    @app.get('/demo/smart-offer')
    def old_smart(current=Depends(driver)):
        with assistant.lock:
            return clock({'offer': assistant.smart_offer(),
                          'queued_order': assistant.trips.snapshot()['queued_order'], 'run_id': runtime.run_id})

    @app.get('/demo/income')
    def income(current=Depends(driver)):
        return clock(dict(assistant.trips.income(), run_id=runtime.run_id))

    @app.get('/demo/map')
    def city_map(current=Depends(driver)):
        nonlocal layout
        if layout is None:
            with (Path(folder)/'zone_distances.csv').open(encoding='utf-8-sig', newline='') as stream:
                layout = build_layout(csv.DictReader(stream))
            layout.pop('distances', None)
        state = runtime.snapshot()
        return clock(dict(layout, driver_zone=state['driver_zone'], simulated_at=state['simulated_at'], run_id=state['run_id']))

    @app.get('/demo/simulation')
    def simulation(current=Depends(driver)):
        return clock(dict(runtime.snapshot(), mode='recorded_shift', speed=1, pause_available=False))

    @app.post('/demo/simulation')
    @app.post('/demo/state')
    @app.post('/demo/orders/{order_id}/skip')
    def immutable(current=Depends(driver)):
        raise HTTPException(409, 'Запись неизменна: перемотка и изменение района недоступны.')

    @app.post('/demo/notifications')
    def notifications_enabled(body: dict, current=Depends(driver)):
        if not isinstance(body.get('enabled'), bool):
            raise HTTPException(422, 'enabled должен быть true или false.')
        with assistant.lock:
            assistant.notifications_enabled = body['enabled']
            return session_payload()

    @app.post('/demo/orders/{order_id}/accept')
    def accept_order(order_id: str, body: dict, current=Depends(driver)):
        with assistant.lock:
            action = 'accept'
            if body.get('price') is not None:
                order = runtime.validate_visible(order_id, run_id=body.get('run_id'), notification_id=body.get('notification_id'))
                notice = next((n for n in runtime.snapshot()['notifications'] if n['id'] == body.get('notification_id')), None)
                if body['price'] != (notice['price'] if notice else order['passenger_price']):
                    action = 'bid'
            return clock(trace_result(assistant.perform(action, order_id, run_id=body.get('run_id'),
                event_id=body.get('event_id') or uuid.uuid4().hex,
                price=body.get('price') if action == 'bid' else None, notification_id=body.get('notification_id'))))

    @app.post('/demo/orders/{order_id}/bid')
    def bid_order(order_id: str, body: dict, current=Depends(driver)):
        return clock(trace_result(assistant.perform('bid', order_id, run_id=body.get('run_id'),
            event_id=body.get('event_id') or uuid.uuid4().hex, price=body.get('price'), notification_id=body.get('notification_id'))))

    @app.post('/demo/orders/{order_id}/complete')
    def complete_order(order_id: str, body: dict, current=Depends(driver)):
        return clock(trace_result(assistant.perform('complete', order_id, run_id=body.get('run_id'),
            event_id=body.get('event_id') or uuid.uuid4().hex)))

    @app.post('/demo/smart-offer/{offer_id}/respond')
    def respond_smart(offer_id: str, body: dict, current=Depends(driver)):
        with assistant.lock:
            state = runtime.snapshot()
            if body.get('run_id') and body['run_id'] != state['run_id']:
                raise RecordedShiftError('Прогон изменился. Обновите состояние.')
            spoken = assistant.utterances.get(offer_id)
            notice_id = spoken.get('notification_id') if spoken else None
            if offer_id.startswith(state['run_id']+':'):
                notice_id = offer_id[len(state['run_id'])+1:]
            notice = next((n for n in state['notifications'] if n['id'] == notice_id), None)
            active_notice = assistant._active_notice(state)
            if not notice or not active_notice or active_notice['id'] != notice_id:
                raise RecordedShiftError('Смарт-уведомление больше не доступно.')
            action = body.get('action')
            text = body.get('text') or {'accept': 'Бери', 'skip': 'Пропустить',
                                       'bid': 'Ставь '+str(body.get('price', ''))+' рублей'}.get(action)
            if not text:
                raise HTTPException(422, 'Укажите действие или текст ответа.')
            return clock(trace_result(assistant.command({'source': 'button', 'text': text,
                'event_id': body.get('event_id') or uuid.uuid4().hex,
                'context': {'run_id': state['run_id'], 'notification_id': notice_id}})))

    @app.get('/demo/recorded/utterances')
    def utterances(current=Depends(driver)):
        return assistant.poll()

    @app.get('/demo/recorded/audio/{utterance_id}')
    def audio(utterance_id: str, current=Depends(driver)):
        with assistant.lock:
            value = assistant.utterances.get(utterance_id)
            if value is None or not assistant.valid(value):
                raise HTTPException(409, 'Реплика больше не актуальна.')
            future = value['future']
            if not future.done():
                raise HTTPException(425, 'Озвучка готовится.')
            path = future.result()
        return FileResponse(path, media_type='audio/wav')

    @app.post('/demo/recorded/speech-ready')
    def speech_ready(body: dict, current=Depends(driver)):
        return assistant.speech_ready(str(body.get('utterance_id', '')))

    @app.post('/demo/recorded/speech-start')
    def speech_start(body: dict, current=Depends(driver)):
        # A calibrated client clock has finite uncertainty. Preserve the reported
        # instant; briefly defer a bounded future estimate instead of rewriting it.
        stamp = body.get('playback_epoch_ms')
        uncertainty = body.get('clock_uncertainty_ms', 0)
        if isinstance(stamp, (int, float)) and isinstance(uncertainty, (int, float)):
            ahead = stamp-time.time()*1000
            if 0 < ahead <= min(500, uncertainty):
                time.sleep(ahead/1000+.002)
        return clock(assistant.speech_start(str(body.get('utterance_id', '')), body.get('playback_epoch_ms'),
                                            uncertainty_ms=body.get('clock_uncertainty_ms', 0)))

    @app.post('/demo/recorded/speech-finish')
    def speech_finish(body: dict, current=Depends(driver)):
        return clock(assistant.speech_finish(str(body.get('utterance_id', '')),
            completed=body.get('completed'), playback_position_ms=body.get('playback_position_ms')))

    @app.post('/demo/recorded/command')
    def command(body: dict, current=Depends(driver)):
        result = trace_result(assistant.command(body))
        # The typical warm synthesis is < 50 ms. Let the client's immediate
        # queue fetch receive a ready reply instead of waiting another poll.
        if result.get('utterance_id'):
            future = assistant.utterances[result['utterance_id']]['future']
            try:
                future.result(timeout=.12)
            except FutureTimeoutError:
                pass
        return result

    @app.post('/demo/telemetry')
    def telemetry(body: ClientTripEvents, current=Depends(driver)):
        return clock(trip_logs.ingest(current, body.events))

    @app.get('/recorded/admin/trips', dependencies=[Depends(admin)])
    def diagnostic_trips(run_id: str = Query(min_length=1, max_length=128)):
        return trip_logs.trips(run_id)

    @app.get('/recorded/admin/trips/{order_id}', dependencies=[Depends(admin)])
    def diagnostic_trip(order_id: str, run_id: str = Query(min_length=1, max_length=128)):
        return trip_logs.report(order_id, run_id)

    @app.post('/me/voice/sessions')
    def voice_create(body: VoiceSessionRequest | None = None, current=Depends(driver), authorization: str = Header(default='')):
        if not prepared['ready'] or runtime.snapshot()['status'] != 'running':
            raise HTTPException(409, 'Сначала запустите запись в панели сервера.')
        token = authorization.partition(' ')[2]
        return clock(sessions.create(current, body.smart_offer_id if body else None,
            client_session_id=body.client_session_id if body else None, owner=token))

    @app.post('/me/voice/sessions/{session_id}/audio')
    async def voice_audio(session_id: str, request: Request, sequence: int = Query(ge=0), current=Depends(driver)):
        if request.headers.get('content-type', '').split(';')[0] not in {'application/octet-stream', 'audio/pcm'}:
            raise HTTPException(415, 'Нужен PCM16 mono 16 kHz.')
        data = bytearray()
        async for part in request.stream():
            data.extend(part)
            if len(data) > MAX_CHUNK_BYTES:
                raise HTTPException(413, 'Слишком большой аудиофрагмент.')
        return await asyncio.to_thread(capture.feed, session_id, current, sequence, bytes(data),
            request.headers.get('X-Audio-Start-Ms'), request.headers.get('X-Audio-Clock-Uncertainty-Ms'))

    @app.delete('/me/voice/sessions/{session_id}')
    def voice_close(session_id: str, current=Depends(driver)):
        return clock(capture.close(session_id, current))

    @app.get('/recorded/admin/state', dependencies=[Depends(admin)])
    def admin_state():
        state = runtime.snapshot()
        return clock({**prepared, 'error': prepared['error'] or assistant.error, 'recording': meta,
            'server': {'project': str(ROOT), 'folder': str(Path(folder).resolve()),
                       'pairing_code': pairing_code, 'pid': os.getpid(),
                       'apk_present': default_apk_path(ROOT).is_file()},
            'simulation': state, 'log_path': str(assistant.log.path) if assistant.log else None,
            'model': model.manifest, 'voice': factory.status() if hasattr(factory, 'status') else {},
            'tts': {'ready': synthesizer.ready, 'error': synthesizer.error},
            'clients': [{'driver_id': key, 'seconds_since_seen': time.time()-seen} for key, seen in clients.items()],
            'actions': runtime.actions(), 'trips': assistant.trips.snapshot()})

    @app.post('/recorded/admin/start', dependencies=[Depends(admin)])
    def admin_start():
        if not prepared['ready']:
            raise HTTPException(409, prepared['error'] or 'Модели ещё готовятся.')
        return clock(assistant.start())

    @app.post('/recorded/admin/shutdown', dependencies=[Depends(admin)])
    def shutdown():
        callback = getattr(app.state, 'request_shutdown', None)
        if callback:
            callback()
        return {'ok': True}

    @app.get('/recorded/admin/log', dependencies=[Depends(admin)])
    def download_log():
        if assistant.log is None:
            raise HTTPException(404, 'Запись ещё не запущена.')
        return FileResponse(assistant.log.path, media_type='text/csv', filename='log.csv')

    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder', required=True)
    parser.add_argument('--shift-id')
    parser.add_argument('--feed-order', choices=['profitable_first', 'recorded_exact'], default='profitable_first')
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=8002)
    parser.add_argument('--pairing-code', default='drivee')
    parser.add_argument('--admin-key-file', default=str(ROOT/'.tools/recorded-admin.key'))
    parser.add_argument('--models', default=str(ROOT/'artifacts/profitability-v1'))
    parser.add_argument('--output', default=str(ROOT/'runs/recorded-shifts'))
    args = parser.parse_args(argv)
    try:
        args.output = recorded_output(args.folder, args.output)
        key_path = outside_recording(args.admin_key_file, args.folder, label='Ключ управления сервером')
    except RecordedShiftError as error:
        parser.error(str(error))
    # Reserve the actual listening socket before CSV/model preparation. A second
    # panel cannot create a competing server while the first is still loading.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    listener.bind((args.host, args.port))
    listener.listen(128)
    if not key_path.exists():
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_text(secrets.token_urlsafe(36), encoding='utf-8')
    import uvicorn
    app = create_recorded_app(args.folder, shift_id=args.shift_id, pairing_code=args.pairing_code,
                             admin_key=key_path.read_text(encoding='utf-8').strip(), models=args.models, output=args.output,
                             feed_order=args.feed_order)
    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, access_log=False))
    app.state.request_shutdown = lambda: setattr(server, 'should_exit', True)
    try:
        server.run(sockets=[listener])
    finally:
        listener.close()


if __name__ == '__main__':
    main()
