"""TTS announcement must report playback failures instead of 'recorded successfully'."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import TFT_Control as C  # noqa: E402


class FakeProc:
    def __init__(self, rc, err=b""):
        self.returncode, self._err = rc, err
        self.stdout = self
    def close(self): pass
    def communicate(self): return (b"", self._err)


def make(monkeypatch, espeak_rc=0, aplay_rc=0, aplay_err=b""):
    t = C.TFTController(config={**C.load_config(), "com3_pin": "915"})
    sent = []
    monkeypatch.setattr(t, "_send", lambda cmd: sent.append(cmd))
    monkeypatch.setattr(C.time, "sleep", lambda s: None)
    procs = iter([FakeProc(espeak_rc, b"espeak broke"), FakeProc(aplay_rc, aplay_err)])
    monkeypatch.setattr(C.subprocess, "Popen", lambda *a, **k: next(procs))
    return t, sent


def test_tts_success_records_and_stops(monkeypatch):
    t, sent = make(monkeypatch)
    t.record_announcement_tts("test")
    assert sent == ["*91521#", "#"]          # record announcement, then stop


def test_playback_failure_is_an_error_and_tft_still_stopped(monkeypatch):
    t, sent = make(monkeypatch, aplay_rc=1, aplay_err=b"ALSA lib conf.c: card is not a string")
    with pytest.raises(RuntimeError, match="recorded silence.*card is not a string"):
        t.record_announcement_tts("test")
    assert sent[-1] == "#"                    # never leave the TFT recording


def test_espeak_failure_is_an_error(monkeypatch):
    t, _ = make(monkeypatch, espeak_rc=1)
    with pytest.raises(RuntimeError, match="espeak failed"):
        t.record_announcement_tts("test")


def test_missing_binary(monkeypatch):
    t = C.TFTController(config={**C.load_config(), "com3_pin": "915"})
    sent = []
    monkeypatch.setattr(t, "_send", lambda cmd: sent.append(cmd))
    monkeypatch.setattr(C.time, "sleep", lambda s: None)
    def nope(*a, **k):
        raise FileNotFoundError(2, "No such file", "espeak")
    monkeypatch.setattr(C.subprocess, "Popen", nope)
    with pytest.raises(RuntimeError, match="espeak not found"):
        t.record_announcement_tts("test")
    assert sent[-1] == "#"
