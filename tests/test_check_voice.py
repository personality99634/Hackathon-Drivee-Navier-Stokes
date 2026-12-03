"""Offline probe uses real session gates with fake acoustics and deterministic jobs."""

from concurrent.futures import Future
import json
import os
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from driver_demand.backend.voice_recognition import QualityRecognizer
from scripts import check_voice as probe


class Clock:
    def __init__(self):
        self.value = 10.0
        self.sleeps = []
        self.on_sleep = lambda: None

    def __call__(self):
        return self.value

    def sleep(self, duration):
        assert 0 < duration <= 0.2
        self.sleeps.append(duration)
        self.value += duration
        self.on_sleep()


class Preview:
    def __init__(self, text="эй драйви где выгодный район"):
        self.text = text
        self.received = []

    def AcceptWaveform(self, data):
        self.received.append(data)
        return False

    def PartialResult(self):
        return json.dumps({"partial": self.text})

    def Reset(self):
        self.text = ""


class Vad:
    def __call__(self, data):
        return self.peek(data)

    def peek(self, data):
        return 0.9 if any(data) else 0.0

    def reset(self):
        pass


def quality(*, preview="эй драйви где выгодный район",
            final="эй драйви где выгодный район", delay=1.0, fail=False, busy_for=0):
    clock, submitted = Clock(), []
    start = clock()

    def submit(data):
        if clock() < start + busy_for:
            return None
        future = Future()
        submitted.append((future, clock(), bytes(data)))
        return future

    def complete():
        for future, created, _ in submitted:
            if not future.done() and clock() >= created + delay:
                if fail:
                    future.set_exception(RuntimeError("decoder failed"))
                else:
                    future.set_result({"text": final, "inference_ms": delay * 1000, "queue_ms": 0})

    clock.on_sleep = complete
    preview_rec = Preview(preview)
    rec = QualityRecognizer(preview_rec, Vad(), submit, engine="test", clock=clock)

    class Factory:
        engine = "test"
        closed = False

        def __call__(self):
            return rec

        def close(self):
            self.closed = True

    return SimpleNamespace(clock=clock, rec=rec, factory=Factory(), submitted=submitted, preview=preview_rec)


def run(fixture, audio=b"\x01\x00" * 3200, **options):
    return probe.run_probe(audio, factory=fixture.factory, clock=fixture.clock,
                           sleep=fixture.clock.sleep, **options)


def test_default_factory_uses_server_selection_without_environment_override(monkeypatch):
    monkeypatch.setenv("DRIVE_VOICE_ENGINE", "gigaam-v3")
    selected = object()
    observed = []
    monkeypatch.setattr(probe, "create_recognizer_factory",
                        lambda: observed.append(os.environ["DRIVE_VOICE_ENGINE"]) or selected)
    assert probe.probe_factory() is selected
    assert observed == ["gigaam-v3"]
    assert os.environ["DRIVE_VOICE_ENGINE"] == "gigaam-v3"


@pytest.mark.parametrize("engine", probe.ENGINES)
@pytest.mark.parametrize("old_value", [None, "vosk"])
def test_engine_override_is_restored(monkeypatch, engine, old_value):
    if old_value is None:
        monkeypatch.delenv("DRIVE_VOICE_ENGINE", raising=False)
    else:
        monkeypatch.setenv("DRIVE_VOICE_ENGINE", old_value)
    monkeypatch.setattr(probe, "create_recognizer_factory", lambda: os.environ["DRIVE_VOICE_ENGINE"])
    assert probe.probe_factory(engine) == engine
    assert os.environ.get("DRIVE_VOICE_ENGINE") == old_value


@pytest.mark.parametrize("old_value", [None, "gigaam-v4"])
def test_factory_creation_failure_restores_environment(monkeypatch, old_value):
    if old_value is None:
        monkeypatch.delenv("DRIVE_VOICE_ENGINE", raising=False)
    else:
        monkeypatch.setenv("DRIVE_VOICE_ENGINE", old_value)

    def broken():
        assert os.environ["DRIVE_VOICE_ENGINE"] == "gigaam-v3"
        raise RuntimeError("factory unavailable")

    monkeypatch.setattr(probe, "create_recognizer_factory", broken)
    with pytest.raises(RuntimeError, match="unavailable"):
        probe.probe_factory("gigaam-v3")
    assert os.environ.get("DRIVE_VOICE_ENGINE") == old_value


def test_async_final_is_pumped_after_waiting_without_flooding_audio():
    f = quality()
    report = run(f)
    assert report["commands"] == ["где выгодный район"]
    assert report["engine"] == "test"
    assert len(f.submitted) == 1 and f.submitted[0][0].done()
    assert sum(f.clock.sleeps) == pytest.approx(1.0, abs=0.021)
    assert [len(chunk) for chunk in f.preview.received] == [6400] * 11
    assert f.rec.closed and f.factory.closed and not f.rec.pending


@pytest.mark.parametrize("preview", ["где выгодный район", "эй драйви где выгодный район"])
def test_unconfirmed_or_missing_wake_never_produces_a_command(preview):
    f = quality(preview=preview, final="где выгодный район")
    report = run(f)
    assert report["commands"] == []
    assert f.factory.closed and f.rec.closed


def test_busy_queue_gets_wall_time_to_drain_before_final_pump():
    f = quality(delay=0.2, busy_for=0.4)
    report = run(f)
    assert report["commands"] == ["где выгодный район"]
    assert len(f.submitted) == 1
    assert sum(f.clock.sleeps) >= 0.6
    assert any(event.get("diagnostics", {}).get("last_reason") == "recognizer_busy"
               for event in report["events"])
    assert f.factory.closed


def test_last_short_network_packet_and_flush_are_nonempty_pcm():
    f = quality()
    report = run(f, b"\x01\x00" * 3201)
    assert report["commands"] == ["где выгодный район"]
    lengths = [len(chunk) for chunk in f.preview.received]
    assert lengths[:2] == [6400, 2]
    assert all(0 < size <= 6400 and size % 2 == 0 for size in lengths)


def test_pending_inference_timeout_is_bounded_and_shuts_down():
    f = quality(delay=100)
    with pytest.raises(TimeoutError, match="inference"):
        run(f)
    assert sum(f.clock.sleeps) == pytest.approx(4.0)
    assert f.submitted[0][0].cancelled()
    assert f.rec.closed and f.factory.closed


def test_overall_deadline_limits_waiting_and_shuts_down():
    f = quality(delay=100)
    with pytest.raises(TimeoutError):
        run(f, timeout_seconds=0.3)
    assert sum(f.clock.sleeps) == pytest.approx(0.3)
    assert f.rec.closed and f.factory.closed


def test_async_decoder_failure_flows_through_session_and_shuts_down():
    f = quality(fail=True)
    with pytest.raises(HTTPException) as error:
        run(f)
    assert error.value.status_code == 503
    assert f.rec.closed and f.factory.closed


def test_create_failure_still_shuts_down_factory():
    class Factory:
        closed = False

        def __call__(self):
            raise RuntimeError("cannot create recognizer")

        def close(self):
            self.closed = True

    factory = Factory()
    with pytest.raises(RuntimeError, match="cannot create"):
        probe.run_probe(b"", factory=factory)
    assert factory.closed


def test_feed_failure_still_shuts_down_recognizer_and_factory():
    f = quality()

    def broken(data):
        raise RuntimeError("cannot feed")

    f.rec.AcceptWaveform = broken
    with pytest.raises(HTTPException):
        run(f)
    assert f.rec.closed and f.factory.closed


def test_interrupted_wait_still_shuts_down_recognizer_and_factory():
    f = quality()

    def interrupted():
        raise KeyboardInterrupt()

    f.clock.on_sleep = interrupted
    with pytest.raises(KeyboardInterrupt):
        run(f)
    assert f.rec.closed and f.factory.closed and f.submitted[0][0].cancelled()


def test_legacy_recognizer_keeps_audio_duration_wake_guard():
    class Legacy(Preview):
        closed = False

        def AcceptWaveform(self, data):
            self.received.append(data)
            self.text = "эй драйви" if len(self.received) == 1 else ""
            if len(self.received) == 67:
                self.text = "бери заказ"
                return True
            return False

        def Result(self):
            return json.dumps({"text": self.text})

        def close(self):
            self.closed = True

    rec = Legacy()
    clock = Clock()
    report = probe.run_probe(bytes(6400 * 65), factory=lambda: rec, clock=clock, sleep=clock.sleep)
    assert report["commands"] == []
    assert any(event.get("reason") == "timeout" for event in report["events"])
    assert not clock.sleeps and rec.closed


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_invalid_timeout_is_rejected_before_factory_creation(timeout):
    with pytest.raises(ValueError, match="finite and positive"):
        probe.run_probe(b"", timeout_seconds=timeout)
