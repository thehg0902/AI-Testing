"""voice.py — v1 TTS shim: Piper if installed, else espeak-ng, else print.

Canned gate lines ("Say that again?", "I only answer to Tim.") are rendered
once to assets/ at first use and then replayed from disk — the rejected path
must never touch a network API (spec §4.3.3).
"""

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"

CANNED = {
    "again": "Say that again?",
    "rejected": "I only answer to Tim.",
    "cancelled": "Cancelled.",
    "guest_on": "Guest mode enabled.",
    "guest_off": "Guest mode ended.",
}


def speak(text: str, cfg: dict | None = None) -> None:
    """Blocking local TTS. Piper > espeak-ng > stdout fallback."""
    voice = (cfg or {}).get("tts", {}).get("voice", "en_GB-alan-medium")
    if shutil.which("piper"):
        wav = _piper_render(text, voice)
        if wav is not None:
            _play_file(wav)
            return
    if shutil.which("espeak-ng"):
        subprocess.run(["espeak-ng", text], check=False)
        return
    print(f"[JARVIS SAYS] {text}")


def speak_canned(key: str, cfg: dict | None = None) -> None:
    """Play a pre-rendered local line; render+cache on first use."""
    ASSETS.mkdir(exist_ok=True)
    voice = (cfg or {}).get("tts", {}).get("voice", "en_GB-alan-medium")
    cached = ASSETS / f"{key}.wav"
    if not cached.exists() and shutil.which("piper"):
        rendered = _piper_render(CANNED[key], voice)
        if rendered is not None:
            shutil.move(rendered, cached)
    if cached.exists():
        _play_file(cached)
    else:
        speak(CANNED[key], cfg)  # still fully local


def _piper_render(text: str, voice: str) -> Path | None:
    out = ASSETS / "_tmp_tts.wav"
    ASSETS.mkdir(exist_ok=True)
    r = subprocess.run(["piper", "--model", voice, "--output_file", str(out)],
                       input=text.encode(), capture_output=True)
    return out if r.returncode == 0 and out.exists() else None


def _play_file(path: Path) -> None:
    import wave

    import numpy as np

    import ears
    with wave.open(str(path), "rb") as f:
        pcm = np.frombuffer(f.readframes(f.getnframes()), dtype=np.int16)
    ears.play(pcm.astype(np.float32) / 32768.0)
