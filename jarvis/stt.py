"""stt.py — v1 speech-to-text shim: faster-whisper, loaded lazily once."""

import numpy as np

_model = None


def _get_model(size: str = "small", compute_type: str = "int8"):
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        _model = WhisperModel(size, device="auto", compute_type=compute_type)
    return _model


def transcribe(wav_16k_f32: np.ndarray, cfg: dict | None = None) -> str:
    s = (cfg or {}).get("stt", {})
    model = _get_model(s.get("model", "small"), s.get("compute_type", "int8"))
    segments, _ = model.transcribe(wav_16k_f32, language="en", beam_size=1,
                                   vad_filter=True)
    return " ".join(seg.text for seg in segments).strip()
