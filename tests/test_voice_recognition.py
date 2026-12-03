"""Deterministic ASR boundary/lifecycle tests; no weights or model runtimes required."""

from concurrent.futures import Future
import json
import sys
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from driver_demand.backend import voice_recognition as vr


def pcm(value, count=1):
    return np.full(vr.FRAME_SAMPLES * count, value, dtype="<i2").tobytes()


class Preview:
    def __init__(self):
        self.text = ""
        self.final = False
        self.resets = 0
        self.received = []

    def AcceptWaveform(self, data):
        self.received.append(data)
        return self.final

    def PartialResult(self):
        return json.dumps({"partial": self.text})

    def Result(self):
        return json.dumps({"text": self.text})

    def Reset(self):
        self.resets += 1
        self.text = ""


class Vad:
    def __init__(self):
        self.frames = []
        self.resets = 0

    def __call__(self, data):
        assert len(data) == vr.FRAME_BYTES
        self.frames.append(data)
        return self.peek(data)

    def peek(self, data):
        value = int(np.frombuffer(data, dtype="<i2")[0])
        # Quiet initial "не" is below the onset threshold but must survive pre-roll.
        return 0.9 if value >= 1000 else 0.4 if value == 100 else 0.0

    def reset(self):
        self.resets += 1


class Jobs:
    def __init__(self, clock=None):
        self.items = []
        self.busy = False
        self.clock = clock

    def __call__(self, data):
        if self.busy:
            return None
        future = Future()
        self.items.append((bytes(data), future))
        return future

    def finish(self, index=-1, text="не бери этот заказ"):
        result = {"text": text, "inference_ms": 123.0, "queue_ms": 7.0}
        if self.clock is not None:
            result["completed_at"] = self.clock()
        self.items[index][1].set_result(result)


def recognizer(**options):
    clock = [10.0]
    preview, vad, jobs = Preview(), Vad(), Jobs(lambda: clock[0])
    options.setdefault("endpoint_seconds", vr.FRAME_SECONDS * 6)
    recognizer = vr.QualityRecognizer(
        preview, vad, jobs, engine="test", clock=lambda: clock[0],
        **options,
    )
    return SimpleNamespace(rec=recognizer, preview=preview, vad=vad, jobs=jobs, clock=clock)


def end_phrase(fixture, value=1000):
    assert not fixture.rec.AcceptWaveform(pcm(value, 4) + pcm(0, 6))
    assert fixture.rec.diagnostics()["pending"]


@pytest.mark.parametrize("preview_final", [False, True])
def test_preview_never_becomes_an_executable_final(preview_final):
    f = recognizer()
    f.preview.text, f.preview.final = "бери", preview_final
    assert not f.rec.AcceptWaveform(pcm(0, 2))
    assert json.loads(f.rec.PartialResult()) == {"partial": "бери"}
    assert json.loads(f.rec.Result()) == {"text": ""}
    assert not f.jobs.items


def test_entire_phrase_and_quiet_initial_negation_reach_final_recognizer():
    f = recognizer()
    # Arbitrary old silence is bounded, but two quiet negation frames are preserved.
    f.rec.AcceptWaveform(pcm(0, 40) + pcm(100, 2) + pcm(1000, 4) + pcm(0, 6))
    assert len(f.jobs.items) == 1
    submitted, _ = f.jobs.items[0]
    assert submitted == pcm(0, 21) + pcm(100, 2) + pcm(1000, 4) + pcm(0, 5)
    f.jobs.finish()
    assert f.rec.AcceptWaveform(b"")
    result = json.loads(f.rec.Result())
    assert result['text'] == 'не бери этот заказ'
    assert result['speech_end_audio_s'] == pytest.approx(46 * vr.FRAME_SECONDS)
    assert not f.rec.AcceptWaveform(b"")
    assert not f.rec.segment and not f.rec.pre_roll
    metrics = f.rec.diagnostics()
    assert metrics["segment_ms"] == pytest.approx(len(submitted) / 32)
    assert metrics["inference_ms"] == 123 and metrics["queue_ms"] == 7
    assert metrics["last_reason"] == "recognized" and not metrics["pending"]
    assert not {"pcm", "audio", "text", "partial", "transcript"} & metrics.keys()
    metrics["last_reason"] = "mutated"
    assert f.rec.diagnostics()["last_reason"] == "recognized"


def test_speech_end_retains_absolute_sample_offset_after_gate_reset():
    f = recognizer()
    f.rec.AcceptWaveform(pcm(0, 7))
    f.rec.Reset()
    f.rec.AcceptWaveform(pcm(1000, 4)+pcm(0, 6))
    f.jobs.finish(text='бери')
    assert f.rec.AcceptWaveform(b'')
    result = json.loads(f.rec.Result())
    assert result['speech_end_audio_s'] == pytest.approx(11*vr.FRAME_SECONDS)


def test_quiet_initial_negation_before_short_pause_survives_200ms_packets():
    f = recognizer(mode="smart_reply", endpoint_seconds=0.928)
    # Quiet "не" (128 ms, p=.4), 320 ms pause, louder "бери" (p=.9).
    # The onset threshold should not erase the earlier negative word.
    data = pcm(0, 40) + pcm(100, 4) + pcm(0, 10) + pcm(1000, 4) + pcm(0, 29)
    for offset in range(0, len(data), 6400):
        assert not f.rec.AcceptWaveform(data[offset:offset + 6400])
    assert len(f.jobs.items) == 1
    assert f.jobs.items[0][0] == pcm(0, 9) + pcm(100, 4) + pcm(0, 10) + pcm(1000, 4) + pcm(0, 5)
    f.jobs.finish(text="не бери")
    assert f.rec.AcceptWaveform(b"")
    assert json.loads(f.rec.Result())["text"] == "не бери"


def test_network_packets_preserve_every_sample_across_vad_frame_boundaries():
    f = recognizer()
    data = pcm(1000, 4) + pcm(0, 6)
    cuts = [2, 638, 1000, 3200, 6400, len(data)]
    start = 0
    for stop in cuts:
        assert not f.rec.AcceptWaveform(data[start:stop])
        start = stop
    assert b"".join(f.vad.frames) == data
    assert not f.rec.remaining
    assert f.jobs.items[0][0] == pcm(1000, 4) + pcm(0, 5)


@pytest.mark.parametrize("already_done", [False, True])
def test_resumed_speech_invalidates_old_final_and_keeps_whole_phrase(already_done):
    f = recognizer()
    end_phrase(f)
    original = f.jobs.items[0][1]
    assert original.set_running_or_notify_cancel()
    if already_done:
        f.jobs.finish(0, "бери")
    assert not f.rec.AcceptWaveform(pcm(2000, 4) + pcm(0, 6))
    assert len(f.jobs.items) == 2
    assert f.jobs.items[1][0] == pcm(1000, 4) + pcm(0, 6) + pcm(2000, 4) + pcm(0, 5)
    if not already_done:
        f.jobs.finish(0, "бери")
    assert not f.rec.AcceptWaveform(b"")
    assert json.loads(f.rec.Result())["text"] == ""
    f.jobs.finish(1, "бери за двести а не за триста")
    assert f.rec.AcceptWaveform(b"")
    assert json.loads(f.rec.Result())["text"] == "бери за двести а не за триста"


def test_queued_stale_future_is_cancelled_on_resumed_speech():
    f = recognizer()
    end_phrase(f)
    obsolete = f.jobs.items[0][1]
    assert not f.rec.AcceptWaveform(pcm(2000, 4))
    assert obsolete.cancelled()
    assert not f.rec.diagnostics()["pending"]


def test_unclassified_partial_vad_tail_cannot_release_an_old_final():
    f = recognizer()
    end_phrase(f)
    f.jobs.finish(0, "бери")
    # One real 200 ms network packet ends with the beginning of a continuation.
    packet = pcm(0, 6) + pcm(2000)[:256]
    assert len(packet) == 6400
    assert not f.rec.AcceptWaveform(packet)
    assert json.loads(f.rec.Result())["text"] == ""
    # The next packet completes that frame, making the old final demonstrably stale.
    assert not f.rec.AcceptWaveform(pcm(2000)[256:] + pcm(2000, 3) + pcm(0, 6))
    assert len(f.jobs.items) == 2
    assert pcm(1000, 4) in f.jobs.items[1][0] and pcm(2000, 4) in f.jobs.items[1][0]


def test_silent_partial_vad_tail_does_not_delay_a_ready_final():
    f = recognizer()
    end_phrase(f)
    f.jobs.finish(0, "бери")
    packet = pcm(0, 6) + pcm(0)[:256]
    assert len(packet) == 6400
    assert f.rec.AcceptWaveform(packet)
    assert json.loads(f.rec.Result())["text"] == "бери"


@pytest.mark.parametrize("mode,endpoint_frames", [("wake", 23), ("smart_reply", 29)])
def test_decode_overlaps_endpoint_pause_but_never_releases_before_it(mode, endpoint_frames):
    # Default production settings, with a completed model result during the
    # pause. The speculative decode changes compute timing, not action timing.
    f = recognizer(mode=mode, endpoint_seconds=None)
    assert f.rec.endpoint_frames == endpoint_frames
    assert not f.rec.AcceptWaveform(pcm(1000, 8) + pcm(0, 10))
    assert len(f.jobs.items) == 1 and f.rec.diagnostics()["pending"]
    assert f.jobs.items[0][0] == pcm(1000, 8) + pcm(0, 5)
    f.jobs.finish(text="бери")
    assert not f.rec.AcceptWaveform(pcm(0, endpoint_frames - 11))
    assert json.loads(f.rec.Result()) == {"text": ""}
    assert f.rec.diagnostics()["pending"]
    assert f.rec.AcceptWaveform(pcm(0))
    result = json.loads(f.rec.Result())
    assert result["text"] == "бери"
    assert result["speech_end_audio_s"] == pytest.approx(8 * vr.FRAME_SECONDS)
    assert not f.rec.diagnostics()["pending"]


@pytest.mark.parametrize("mode", ["wake", "smart_reply"])
def test_ready_speculative_accept_cannot_omit_later_negative_continuation(mode):
    f = recognizer(mode=mode, endpoint_seconds=None)
    assert not f.rec.AcceptWaveform(pcm(1000, 8) + pcm(0, 10))
    f.jobs.finish(text="бери")
    # The driver pauses for 576 ms, still inside both original boundaries,
    # then says an explicit correction. No early 'бери' may escape.
    assert not f.rec.AcceptWaveform(pcm(0, 8))
    assert not f.rec.AcceptWaveform(pcm(2000, 8))
    assert not f.rec.diagnostics()["pending"]
    assert f.rec.diagnostics()["last_reason"] == "listening"
    assert json.loads(f.rec.Result()) == {"text": ""}
    assert not f.rec.AcceptWaveform(pcm(0, 10))
    assert len(f.jobs.items) == 2
    assert f.jobs.items[1][0] == pcm(1000, 8) + pcm(0, 18) + pcm(2000, 8) + pcm(0, 5)
    f.jobs.finish(text="бери нет не бери")
    assert f.rec.AcceptWaveform(pcm(0, f.rec.endpoint_frames - 10))
    assert json.loads(f.rec.Result())["text"] == "бери нет не бери"


def test_short_prefix_is_not_discarded_at_speculative_decode_boundary():
    f = recognizer(mode="smart_reply", endpoint_seconds=None)
    assert not f.rec.AcceptWaveform(pcm(1000, 3) + pcm(0, 10))
    assert f.rec.segment and not f.jobs.items
    assert not f.rec.AcceptWaveform(pcm(2000, 8) + pcm(0, 10))
    assert f.jobs.items[0][0] == pcm(1000, 3) + pcm(0, 10) + pcm(2000, 8) + pcm(0, 5)


def test_failed_inference_cannot_fall_back_to_preview_command():
    f = recognizer()
    end_phrase(f)
    f.preview.text, f.preview.final = "бери", True
    f.jobs.items[0][1].set_exception(RuntimeError("decoder failed"))
    with pytest.raises(RuntimeError, match="decoder failed"):
        f.rec.AcceptWaveform(pcm(0, 6) + pcm(0)[:256])
    assert json.loads(f.rec.Result())["text"] == ""
    f.rec.close()
    assert not f.rec.remaining and not f.rec.segment and not f.rec.diagnostics()["pending"]


@pytest.mark.parametrize("close", [False, True])
@pytest.mark.parametrize("running", [False, True])
def test_reset_and_close_clear_pcm_and_revoke_pending_results(close, running):
    f = recognizer()
    end_phrase(f)
    future = f.jobs.items[0][1]
    if running:
        assert future.set_running_or_notify_cancel()
    assert not f.rec.AcceptWaveform(pcm(0)[:80])
    assert f.rec.remaining
    (f.rec.close if close else f.rec.Reset)()
    assert not f.rec.remaining and not f.rec.segment and not f.rec.pre_roll
    assert not f.rec.diagnostics()["pending"] and not f.rec.partial
    assert f.vad.resets == 1
    if running:
        f.jobs.finish(0, "stale command")
    else:
        assert future.cancelled()
    assert json.loads(f.rec.Result())["text"] == ""
    if close:
        f.rec.close()
        with pytest.raises(RuntimeError, match="closed"):
            f.rec.AcceptWaveform(pcm(1000))
    else:
        assert not f.rec.AcceptWaveform(b"")
        end_phrase(f, 2000)
        assert f.jobs.items[-1][0] == pcm(2000, 4) + pcm(0, 5)


def test_overlong_utterance_cannot_execute_its_truncated_tail():
    f = recognizer(max_segment_seconds=20 * vr.FRAME_SECONDS)
    assert f.rec.AcceptWaveform(pcm(1000, 20))
    assert json.loads(f.rec.Result())["text"] == ""
    assert f.rec.diagnostics()["last_reason"] == "utterance_too_long"
    assert not f.rec.segment and f.rec.blocked and not f.jobs.items
    assert not f.rec.AcceptWaveform(pcm(2000, 30))
    assert not f.jobs.items
    assert not f.rec.AcceptWaveform(pcm(0, 6))
    assert not f.rec.blocked
    end_phrase(f, 3000)
    assert f.jobs.items[-1][0] == pcm(3000, 4) + pcm(0, 5)


def test_silence_while_waiting_does_not_discard_a_valid_near_limit_final():
    f = recognizer(endpoint_seconds=0.736)
    assert not f.rec.AcceptWaveform(pcm(1000, 344) + pcm(0, 23))
    assert f.rec.diagnostics()["pending"]
    assert len(f.jobs.items[0][0]) / 32000 == pytest.approx(11.168)
    f.jobs.finish(0, "полная допустимая фраза")
    assert f.rec.AcceptWaveform(pcm(0, 8))
    assert json.loads(f.rec.Result())["text"] == "полная допустимая фраза"
    assert f.rec.diagnostics()["last_reason"] == "recognized"


def test_long_speech_block_preserves_hysteresis_for_quiet_continuation():
    f = recognizer(max_segment_seconds=20 * vr.FRAME_SECONDS)
    assert f.rec.AcceptWaveform(pcm(1000, 20))
    f.rec.Result()
    assert f.rec.blocked
    assert not f.rec.AcceptWaveform(pcm(100, 6))
    assert f.rec.blocked, "Continuing low-confidence speech was mistaken for a separating pause"
    assert not f.rec.AcceptWaveform(pcm(2000, 4) + pcm(0, 6))
    assert not f.jobs.items, "The clipped end of the overlong utterance became a fresh command"


def test_noise_and_short_speech_do_not_submit_but_valid_speech_still_works():
    f = recognizer()
    assert not f.rec.AcceptWaveform(pcm(0, 1000))
    assert len(f.rec.pre_roll) <= 24 and not f.rec.segment and not f.jobs.items
    assert not f.rec.AcceptWaveform(pcm(1000, 3) + pcm(0, 6))
    assert not f.jobs.items and not f.rec.segment
    end_phrase(f)
    assert len(f.jobs.items) == 1


def test_vad_hysteresis_keeps_quiet_continuation_after_speech_onset():
    f = recognizer()
    assert not f.rec.AcceptWaveform(pcm(100, 20))
    assert not f.jobs.items
    assert not f.rec.AcceptWaveform(pcm(1000) + pcm(100, 3) + pcm(0, 6))
    assert len(f.jobs.items) == 1


def test_busy_queue_retries_without_losing_phrase():
    f = recognizer()
    f.jobs.busy = True
    assert not f.rec.AcceptWaveform(pcm(1000, 4) + pcm(0, 6))
    assert f.rec.diagnostics()["last_reason"] == "recognizer_busy"
    assert not f.rec.diagnostics()["pending"]
    f.jobs.busy = False
    assert not f.rec.AcceptWaveform(pcm(0))
    assert f.jobs.items[0][0] == pcm(1000, 4) + pcm(0, 5)


def test_inference_timeout_revokes_pending_job():
    f = recognizer()
    end_phrase(f)
    future = f.jobs.items[0][1]
    f.clock[0] += 4.01
    with pytest.raises(TimeoutError):
        f.rec.AcceptWaveform(b"")
    assert future.cancelled() and not f.rec.diagnostics()["pending"]
    assert json.loads(f.rec.Result())["text"] == ""


def test_timely_completed_result_survives_delayed_next_audio_packet():
    f = recognizer()
    end_phrase(f)
    f.clock[0] += 0.125
    f.jobs.finish(text="ставь двести")
    # A previous city validation/network round trip delayed the next packet.
    f.clock[0] += 4.4
    assert f.rec.AcceptWaveform(pcm(0))
    assert json.loads(f.rec.Result())["text"] == "ставь двести"


def test_late_completed_inference_still_exceeds_budget():
    f = recognizer()
    end_phrase(f)
    f.clock[0] += 4.01
    f.jobs.finish(text="бери")
    with pytest.raises(TimeoutError):
        f.rec.AcceptWaveform(pcm(0))
    assert not f.rec.diagnostics()["pending"]
    assert json.loads(f.rec.Result())["text"] == ""


def test_worker_runtime_budget_counts_work_before_submit_returned():
    f = recognizer()
    end_phrase(f)
    f.jobs.items[0][1].set_result({"text": "бери", "inference_ms": 4100.0,
                                 "queue_ms": 0.0, "completed_at": f.clock[0]})
    with pytest.raises(TimeoutError):
        f.rec.AcceptWaveform(pcm(0))
    assert json.loads(f.rec.Result())["text"] == ""


def test_speech_resumed_before_delayed_poll_revokes_timely_final():
    f = recognizer()
    end_phrase(f)
    f.clock[0] += 0.125
    f.jobs.finish(text="бери")
    f.clock[0] += 4.4
    assert not f.rec.AcceptWaveform(pcm(1000))
    assert json.loads(f.rec.Result())["text"] == ""


def test_silero_pcm_normalization_context_state_and_reset():
    calls = []

    def run(outputs, inputs):
        calls.append({key: value.copy() for key, value in inputs.items()})
        return np.array([[0.75]], dtype=np.float32), inputs["state"] + 1

    stream = vr.SileroStream(SimpleNamespace(run=run))
    assert stream(pcm(16384)) == pytest.approx(0.75)
    assert calls[0]["input"].shape == (1, 576)
    assert np.all(calls[0]["input"][:, :64] == 0)
    assert np.all(calls[0]["input"][:, 64:] == 0.5)
    assert calls[0]["state"].shape == (2, 1, 128)
    assert calls[0]["sr"].dtype == np.int64 and calls[0]["sr"] == 16000
    stream(pcm(-16384))
    assert np.all(calls[1]["input"][:, :64] == 0.5)
    assert np.all(calls[1]["input"][:, 64:] == -0.5)
    assert np.all(calls[1]["state"] == 1)
    stream.reset()
    assert not np.any(stream.state) and not np.any(stream.context)
    with pytest.raises(ValueError, match="32 ms"):
        stream(pcm(1)[:-2])


def test_silero_partial_frame_peek_does_not_advance_context_or_recurrent_state():
    calls = []

    def run(outputs, inputs):
        calls.append({key: value.copy() for key, value in inputs.items()})
        return np.array([[0.75]], dtype=np.float32), inputs["state"] + 1

    stream = vr.SileroStream(SimpleNamespace(run=run))
    stream(pcm(16384))
    state, context = stream.state.copy(), stream.context.copy()
    assert stream.peek(pcm(-16384)[:256]) == pytest.approx(0.75)
    assert np.array_equal(stream.state, state) and np.array_equal(stream.context, context)
    assert calls[-1]["input"].shape == (1, 576)
    assert np.all(calls[-1]["input"][:, :64] == 0.5)
    assert np.all(calls[-1]["input"][:, 64:192] == -0.5)
    assert np.all(calls[-1]["input"][:, 192:] == 0)
    stream(pcm(-16384))
    assert np.array_equal(calls[-1]["state"], state)
    assert np.array_equal(calls[-1]["input"][:, :64], context)


class ControlledTranscriber:
    engine = "gigaam-v4"

    def __init__(self):
        self.started, self.release = threading.Event(), threading.Event()
        self.release.set()
        self.calls = []
        self.loads = 0

    def load(self):
        self.loads += 1

    def transcribe(self, data):
        self.calls.append(data)
        self.started.set()
        assert self.release.wait(3), "Test worker was never released"
        return "распознанная фраза"


@pytest.fixture
def factory(monkeypatch, tmp_path):
    monkeypatch.setattr(vr, "VoskRecognizerFactory", lambda model_path: lambda: Preview())
    transcriber = ControlledTranscriber()
    monkeypatch.setattr(vr, "CommandTranscriber", lambda *args: transcriber)
    clock = [10.0]
    monkeypatch.setattr(vr.time, "monotonic", lambda: clock[0])
    instance = vr.QualityRecognizerFactory(root=tmp_path)
    yield SimpleNamespace(rec=instance, clock=clock, transcriber=transcriber, root=tmp_path)
    transcriber.release.set()
    instance.close()
    if instance.worker is not None:
        instance.worker.join(timeout=1)
        assert not instance.worker.is_alive(), "Closed factory retained its inference worker"


def hold_running(factory):
    factory.transcriber.release.clear()
    future = factory.rec._submit(pcm(1000))
    assert future is not None and factory.transcriber.started.wait(1)
    assert future.running()
    return future


def decoder_pcm(value):
    return vr.DECODE_PADDING + pcm(value) + vr.DECODE_PADDING


def test_factory_capacity_includes_running_and_waiting_tasks(factory):
    f = factory.rec
    running = hold_running(factory)
    futures = [f._submit(pcm(2000)) for _ in range(3)]
    assert all(future is not None for future in futures)
    assert f._submit(pcm(2000)) is None
    assert factory.transcriber.calls == [decoder_pcm(1000)], "Inference ran concurrently despite a single model worker"
    factory.clock[0] += 0.125
    factory.transcriber.release.set()
    assert running.result(timeout=1)["inference_ms"] == 125
    result = futures[0].result(timeout=1)
    assert result["text"] == "распознанная фраза"
    assert result["queue_ms"] == 125 and result["inference_ms"] == 0
    for future in futures:
        future.result(timeout=1)
    assert f._submit(pcm(2000)).result(timeout=1)["text"] == "распознанная фраза"


def test_factory_cancelling_waiters_cannot_grow_retained_executor_queue(factory):
    f = factory.rec
    running = hold_running(factory)
    accepted = 0
    for _ in range(20):
        waiting = f._submit(pcm(2000))
        if waiting is not None:
            accepted += 1
            waiting.cancel()
    assert accepted <= 3, "Cancelled work items must retain their bounded queue slots until the worker consumes them"
    factory.transcriber.release.set()
    running.result(timeout=1)


def test_factory_stale_queued_job_does_not_run_model(factory):
    running = hold_running(factory)
    future = factory.rec._submit(pcm(2000))
    factory.clock[0] += 2.6
    factory.transcriber.release.set()
    running.result(timeout=1)
    with pytest.raises(TimeoutError, match="queue"):
        future.result(timeout=1)
    assert factory.transcriber.calls == [decoder_pcm(1000)]
    assert factory.rec._submit(pcm(3000)).result(timeout=1)["text"] == "распознанная фраза"


def test_factory_decode_failure_does_not_kill_worker_or_exhaust_capacity(factory):
    original = factory.transcriber.transcribe

    def broken(data):
        raise RuntimeError("decoder failed")

    factory.transcriber.transcribe = broken
    future = factory.rec._submit(pcm(1000))
    with pytest.raises(RuntimeError, match="decoder failed"):
        future.result(timeout=1)
    factory.transcriber.transcribe = original
    assert factory.rec._submit(pcm(2000)).result(timeout=1)["text"] == "распознанная фраза"


def test_factory_close_cancels_waiters_and_rejects_new_tasks(factory):
    running = hold_running(factory)
    future = factory.rec._submit(pcm(2000))
    factory.rec.close()
    assert future.cancelled()
    assert factory.rec._submit(pcm(1000)) is None
    factory.transcriber.release.set()
    running.result(timeout=1)


def test_factory_warmup_and_channels_use_only_fake_runtime(factory, monkeypatch):
    created = []
    path = factory.root / "silero-vad" / "silero_vad.onnx"
    path.parent.mkdir()
    path.touch()

    def session(*args, **kwargs):
        created.append((args, kwargs))
        return object()

    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(SessionOptions=SimpleNamespace, InferenceSession=session))
    wake = factory.rec()
    reply = factory.rec.create_smart_reply()
    assert wake.mode == "wake" and reply.mode == "smart_reply"
    assert wake.endpoint_frames < reply.endpoint_frames
    assert wake.vad is not reply.vad and wake.vad.session is reply.vad.session
    assert len(created) == 1
    assert factory.rec.status() == {"engine": "gigaam-v4", "ready": True, "error": None}
    wake.close()
    reply.close()


def test_factory_status_is_not_ready_after_close(factory):
    factory.rec.vad_session = object()
    factory.rec.warmup()
    assert factory.rec.status()["ready"]
    factory.rec.close()
    assert not factory.rec.status()["ready"]


@pytest.mark.parametrize("engine,names", [("gigaam-v4", vr.V4_FILES), ("gigaam-v3", vr.V3_FILES)])
def test_model_ready_requires_every_local_file(tmp_path, engine, names):
    folder = tmp_path / ("gigaam-v4-ctc-int8" if engine == "gigaam-v4" else "gigaam-v3-rnnt-int8")
    folder.mkdir()
    for name in names[:-1]:
        (folder / name).touch()
    assert not vr.model_ready(tmp_path, engine)
    (folder / names[-1]).touch()
    assert vr.model_ready(tmp_path, engine)


def test_hybrid_selects_context_model_and_serializes_both_decoders(monkeypatch, tmp_path):
    decoders = {}

    def decoder(engine, *args):
        instance = ControlledTranscriber()
        instance.engine = engine
        decoders[engine] = instance
        return instance

    monkeypatch.setattr(vr, "CommandTranscriber", decoder)
    monkeypatch.setattr(vr, "VoskRecognizerFactory", lambda path: lambda: Preview())
    f = vr.QualityRecognizerFactory("hybrid", root=tmp_path)
    f.vad_session = object()
    ordinary = decoders["gigaam-v4"]
    reply = decoders["gigaam-v3"]
    try:
        wake, smart = f(), f.create_smart_reply()
        assert wake.engine == "gigaam-v4" and smart.engine == "gigaam-v3"
        assert ordinary.loads == reply.loads == 1
        ordinary.release.clear()
        one = wake.submit(pcm(1000))
        assert ordinary.started.wait(1)
        two = smart.submit(pcm(2000))
        assert not reply.started.is_set(), "Two CPU models must share the same bounded worker"
        ordinary.release.set()
        one.result(timeout=1)
        two.result(timeout=1)
        assert ordinary.calls == [decoder_pcm(1000)] and reply.calls == [decoder_pcm(2000)]
        assert f.status()["engine"] == "hybrid"
    finally:
        ordinary.release.set()
        reply.release.set()
        f.close()
        if f.worker:
            f.worker.join(timeout=1)
            assert not f.worker.is_alive()


def test_auto_prefers_hybrid_only_when_both_sets_are_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(vr, "MODEL_ROOT", tmp_path)
    monkeypatch.delenv("DRIVE_VOICE_ENGINE", raising=False)
    for engine, folder, files in (
        ("gigaam-v4", "gigaam-v4-ctc-int8", vr.V4_FILES),
        ("gigaam-v3", "gigaam-v3-rnnt-int8", vr.V3_FILES),
    ):
        path = tmp_path / folder
        path.mkdir()
        for name in files:
            (path / name).touch()
        factory = vr.create_recognizer_factory()
        assert factory.engine == ("gigaam-v4" if engine == "gigaam-v4" else "hybrid")
        factory.close()


@pytest.mark.parametrize("engine", ["hybrid", "vosk", "gigaam-v33"])
def test_standalone_transcriber_rejects_unknown_engine_instead_of_using_v3(engine):
    with pytest.raises(ValueError, match="decoder"):
        vr.CommandTranscriber(engine)
