"""ears.py — v1 audio capture: mic -> VAD-gated 16 kHz float32 utterance.

Minimal v1 component (the v2 spec presumes it exists; the repo had none).
Single shared capture path: main.py, enroll.py, and calibrate.py all record
through record_utterance() — no duplicated audio code (spec T3.1).

All hardware imports are lazy so importing this module never requires a mic
(unit tests and headless CI import it freely).
"""

import time

import numpy as np

SR = 16000
FRAME = 512                     # Silero VAD v5+ requires 512-sample windows @16 kHz
_vad = None                     # loaded once


def _get_vad():
    global _vad
    if _vad is None:
        from silero_vad import load_silero_vad
        _vad = load_silero_vad()
    return _vad


def _is_speech(frame_f32: np.ndarray, threshold: float = 0.5) -> bool:
    import torch
    with torch.no_grad():
        p = _get_vad()(torch.from_numpy(frame_f32), SR).item()
    return p >= threshold


def record_utterance(silence_ms: int = 700, max_s: float = 30.0,
                     preroll_s: float = 0.5, start_timeout_s: float = 10.0):
    """Blocking: record from the default mic until `silence_ms` of quiet.

    Returns (wav float32 @16 kHz, voiced_seconds). Returns (None, 0.0) if no
    speech starts within start_timeout_s.
    """
    import sounddevice as sd

    frames, preroll = [], []
    voiced_frames = 0
    started = False
    silent_run = 0
    need_silent = int(silence_ms / 1000 * SR / FRAME)
    t0 = time.monotonic()

    with sd.InputStream(samplerate=SR, channels=1, dtype="float32",
                        blocksize=FRAME) as stream:
        while True:
            block, _ = stream.read(FRAME)
            frame = block[:, 0].copy()
            speech = _is_speech(frame)
            if not started:
                preroll.append(frame)
                preroll = preroll[-int(preroll_s * SR / FRAME):]
                if speech:
                    started = True
                    frames.extend(preroll)   # keep audio from just before onset
                elif time.monotonic() - t0 > start_timeout_s:
                    return None, 0.0
                continue
            frames.append(frame)
            if speech:
                voiced_frames += 1
                silent_run = 0
            else:
                silent_run += 1
                if silent_run >= need_silent:
                    break
            if len(frames) * FRAME / SR > max_s:
                break

    wav = np.concatenate(frames).astype(np.float32)
    return wav, voiced_frames * FRAME / SR


def trim_silence(wav: np.ndarray, threshold: float = 0.5) -> np.ndarray:
    """Drop leading/trailing non-speech frames (used by enroll.py)."""
    n = len(wav) // FRAME
    flags = [_is_speech(wav[i * FRAME:(i + 1) * FRAME]) for i in range(n)]
    if not any(flags):
        return wav
    first, last = flags.index(True), n - 1 - flags[::-1].index(True)
    return wav[first * FRAME:(last + 1) * FRAME]


def beep(freq: float = 880.0, dur_s: float = 0.12):
    import sounddevice as sd
    t = np.linspace(0, dur_s, int(SR * dur_s), endpoint=False)
    tone = (0.25 * np.sin(2 * np.pi * freq * t)).astype(np.float32)
    sd.play(tone, SR, blocking=True)


def play(wav: np.ndarray):
    import sounddevice as sd
    sd.play(wav.astype(np.float32), SR, blocking=True)
