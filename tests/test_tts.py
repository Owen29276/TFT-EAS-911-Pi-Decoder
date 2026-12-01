"""TTS announcements: report playback failures, and wait out the TFT's replay."""

import io
import logging
import struct
import sys
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import TFT_Control as C  # noqa: E402


def wav(seconds: float, rate: int = 22050, streamed: bool = False) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(b"\0\0" * int(rate * seconds))
    data = bytearray(buf.getvalue())
    if streamed:   # espeak --stdout can't seek back, so the size fields are bogus
        data[4:8] = struct.pack("<I", 0xFFFFFFFF)
        data[40:44] = struct.pack("<I", 0xFFFFFFFF)
    return bytes(data)


class Done:
    def __init__(self, rc=0, out=b"", err=b""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class Clock:
    """Fake time: sleep() advances monotonic() so waits can be checked exactly."""
    def __init__(self): self.t, self.sleeps = 1000.0, []
    def monotonic(self): return self.t
    def sleep(self, s): self.sleeps.append(s); self.t += s


def make(monkeypatch, espeak=None, aplay=None, margin=2.0):
    t = C.TFTController(config={**C.load_config(), "com3_pin": "915", "com3_replay_margin": margin})
    sent, runs = [], []
    clock = Clock()
    sleeps = clock.sleeps
    monkeypatch.setattr(t, "_send", lambda cmd: sent.append(cmd))
    monkeypatch.setattr(C.time, "sleep", clock.sleep)
    monkeypatch.setattr(C.time, "monotonic", clock.monotonic)
    results = iter([espeak or Done(out=wav(4.0)), aplay or Done()])
    def run(cmd, **kw):
        runs.append((cmd[0], kw.get("input")))
        return next(results)
    monkeypatch.setattr(C.subprocess, "run", run)
    return t, sent, sleeps, runs


def test_wav_seconds_handles_normal_and_streamed_headers():
    assert C.wav_seconds(wav(3.5)) == pytest.approx(3.5, abs=0.01)
    assert C.wav_seconds(wav(3.5, streamed=True)) == pytest.approx(3.5, abs=0.01)
    assert C.wav_seconds(b"garbage" * 10) >= 0


def test_tts_records_plays_and_returns_length(monkeypatch):
    t, sent, sleeps, runs = make(monkeypatch)
    assert t.record_announcement_tts("test") == pytest.approx(4.0, abs=0.01)
    assert sent == ["*91509#", "#"]                       # voice message (what 41 airs), then stop
    assert runs[1][0] == "aplay" and runs[1][1] == wav(4.0)   # exactly the rendered speech
    assert C.AUDIO_TAIL_S in sleeps                       # sound-card buffer drains before stop


def test_playback_failure_is_an_error_and_tft_still_stopped(monkeypatch):
    t, sent, _, _ = make(monkeypatch, aplay=Done(1, err=b"ALSA lib conf.c: card is not a string"))
    with pytest.raises(RuntimeError, match="recorded silence.*card is not a string"):
        t.record_announcement_tts("test")
    assert sent[-1] == "#"                                # never leave the TFT recording


def test_espeak_failure_never_starts_recording(monkeypatch):
    t, sent, _, _ = make(monkeypatch, espeak=Done(1, err=b"espeak broke"))
    with pytest.raises(RuntimeError, match="espeak failed"):
        t.record_announcement_tts("test")
    assert sent == []


def test_missing_espeak(monkeypatch):
    t = C.TFTController(config={**C.load_config(), "com3_pin": "915"})
    monkeypatch.setattr(t, "_send", lambda cmd: pytest.fail("sent a command"))
    def nope(*a, **k):
        raise FileNotFoundError
    monkeypatch.setattr(C.subprocess, "run", nope)
    with pytest.raises(RuntimeError, match="espeak not found"):
        t.record_announcement_tts("test")


def test_originate_with_tts_waits_for_the_replay(monkeypatch):
    t, sent, sleeps, _ = make(monkeypatch, espeak=Done(out=wav(9.0)), margin=2.0)
    monkeypatch.setattr(C, "load_location_keys", lambda: {"1": {"name": "Tompkins", "fips": ["036109"]}})
    monkeypatch.setattr(C, "decode_header", lambda same, tz="": "test announcement")
    t.originate_with_tts("DMO", "1", "01")
    i = sent.index("#")                                   # recording stopped here
    assert sent[i + 1] == "*91541#"                       # then originate with pre-recorded audio
    assert pytest.approx(11.0, abs=0.01) in sleeps        # 9 s replay + 2 s step gap


def test_originate_after_manual_recording_waits_for_replay(monkeypatch):
    """VoIP / manual: the replay is as long as the recording window was."""
    t, sent, sleeps, _ = make(monkeypatch, margin=2.0)
    t.record_announcement()
    C.time.sleep(12.0)                                    # someone talks for 12 s
    t.stop()
    sleeps.clear()
    t.originate("DMO", "1", "01", audio="p")
    assert sleeps[0] == pytest.approx(14.0, abs=0.01)     # 12 s replay + 2 s margin, before sending
    assert sent[-4:] == ["*91541#", "31#", "1#", "01#"]


def test_no_wait_once_replay_is_over(monkeypatch):
    t, sent, sleeps, _ = make(monkeypatch, margin=2.0)
    t.record_announcement(); C.time.sleep(5.0); t.stop()
    C.time.sleep(30.0)                                    # replay long finished
    sleeps.clear()
    t.originate("DMO", "1", "01", audio="n")
    assert sleeps == []                                   # no replay wait, no gaps between steps
    assert sent[-4:] == ["*91540#", "31#", "1#", "01#"]   # only the first step has *


def test_originate_star_only_on_first_step_and_masks_pin(monkeypatch, caplog):
    t = C.TFTController(config={**C.load_config(), "com3_pin": "915", "com3_replay_margin": 3.0})
    sent, sleeps = [], []
    monkeypatch.setattr(t, "_send", lambda cmd: sent.append(cmd))
    monkeypatch.setattr(C.time, "sleep", lambda s: sleeps.append(s))
    with caplog.at_level(logging.INFO, logger="tft_control"):
        t.originate("RWT", "1", "01", audio="n")
    # probed on hardware: a '*' on later steps is read as a new (wrong-PIN) command
    assert sent == ["*91540#", f"{C.TFT_EVENTS['RWT']}#", "1#", "01#"]
    assert "915" not in caplog.text and "Originate RWT" in caplog.text


@pytest.mark.parametrize("given,want", [("1", "1"), ("1,2", "12"), ("1,10", "10"), ("10", "0"),
                                        ("1269", "1269"), ("2, 9", "29")])
def test_location_keys_to_dtmf(given, want):
    assert C.dtmf_location_keys(given) == want


@pytest.mark.parametrize("bad", ["11", "1,14", "", "x"])
def test_location_keys_rejected(bad):
    with pytest.raises(ValueError):
        C.dtmf_location_keys(bad)


def test_espeak_used_when_piper_absent(monkeypatch):
    t, sent, sleeps, runs = make(monkeypatch)
    monkeypatch.setattr(t, "_piper_model", lambda: None)
    t.record_announcement_tts("test")
    assert runs[0][0] == "espeak"


def test_piper_used_when_installed(monkeypatch, tmp_path):
    t, sent, sleeps, runs = make(monkeypatch)
    model = tmp_path / "v.onnx"; model.write_bytes(b"x")
    monkeypatch.setattr(t, "_piper_model", lambda: model)
    def run(cmd, **kw):
        runs.append((cmd, kw.get("input")))
        if "piper" in cmd:
            open(cmd[cmd.index("-f") + 1], "wb").write(wav(3.0))
        return Done()
    monkeypatch.setattr(C.subprocess, "run", run)
    assert t.record_announcement_tts("hello") == pytest.approx(3.0, abs=0.01)
    assert runs[0][0][1:3] == ["-m", "piper"] and runs[0][1] == b"hello"
    assert runs[1][0][0] == "aplay" and runs[1][1] == wav(3.0)


def test_engine_piper_without_voice_is_a_clear_error(monkeypatch, tmp_path):
    t = C.TFTController(config={**C.load_config(), "tts_engine": "piper",
                                "tts_voice": str(tmp_path / "missing.onnx")})
    with pytest.raises(RuntimeError, match="install_piper"):
        t._piper_model()
