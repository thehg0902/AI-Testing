"""enroll.py — guided voiceprint enrollment (spec T3).

Records 25 clips across three distance conditions, embeds them, writes
enrolled.npy / centroid.npy, and prints a pairwise-similarity sanity table.

Usage:
    python enroll.py             # full 25-clip enrollment (overwrites)
    python enroll.py --append    # add clips without discarding history

Quality gates per clip (spec T3.1): voiced >= 2.0 s, no clipping, RMS floor.
Any clip whose max similarity to the others is < 0.45 is flagged and
re-recorded (likely a bad take).
"""

import argparse
import sys
import wave
from pathlib import Path

import numpy as np
import yaml

import ears
from identity import VoiceGate

ROOT = Path(__file__).resolve().parent
MIN_VOICED_S = 2.0
RMS_FLOOR = 0.01
CLIP_LEVEL = 0.99
FLAG_SIM = 0.45

PHRASES = [
    "Jarvis, what's on my calendar for tomorrow morning?",
    "Open the Studio Sol project folder and list the recent files.",
    "Search the web for HVAC website pricing in Ontario.",
    "The quick brown fox jumps over the lazy dog.",
    "Take a screenshot and tell me what's on my screen.",
    "Write a draft email to the dental clinic in Markham.",
    "Remember that I train Muay Thai on Tuesday and Thursday.",
    "How many billable hours did I log this week so far?",
    "Play something instrumental and lower the volume slightly.",
    "That's confirmed. Go ahead and push it live.",
    "Zero, one, two, three, four, five, six, seven, eight, nine.",
    "She sells seashells by the seashore on a sunny Sunday.",
    "Stop. New topic. Go to sleep. Confirm.",
    "Summarize today's leads and save the notes to the sandbox.",
    "Good morning Jarvis — run the daily briefing.",
]

# (condition, distance instruction, 1-based phrase numbers) — spec T3.2
CONDITIONS = [
    ("A", "AT YOUR DESK (~0.5 m from the mic)", list(range(1, 16))),
    ("B", "LEANED BACK (~1.5 m from the mic)", [1, 4, 8, 11, 13]),
    ("C", "ACROSS THE ROOM (~3 m from the mic)", [2, 5, 11, 13, 15]),
]


def save_wav(path: Path, wav: np.ndarray):
    pcm = (np.clip(wav, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(ears.SR)
        f.writeframes(pcm.tobytes())


def record_clip(phrase: str) -> np.ndarray:
    """One take with quality gates; loops until the take passes."""
    while True:
        print(f'\n  SAY: "{phrase}"')
        ears.beep()
        wav, voiced_s = ears.record_utterance(silence_ms=800)
        if wav is None:
            print("  … heard nothing, again:")
            continue
        wav = ears.trim_silence(wav)
        rms = float(np.sqrt(np.mean(wav**2)))
        if voiced_s < MIN_VOICED_S:
            print(f"  ✗ too short ({voiced_s:.1f} s voiced, need {MIN_VOICED_S}) — again:")
        elif np.max(np.abs(wav)) >= CLIP_LEVEL:
            print("  ✗ clipping — back off the mic or lower gain, again:")
        elif rms < RMS_FLOOR:
            print("  ✗ too quiet — speak up or raise gain, again:")
        else:
            print(f"  ✓ ok ({voiced_s:.1f} s voiced, rms {rms:.3f})")
            return wav


def sanity_table(embs: np.ndarray, labels: list) -> list:
    """Print per-clip max similarity to the rest; return flagged indices."""
    flagged = []
    print("\nSanity table (max cosine similarity to other clips):")
    for i in range(len(embs)):
        others = np.delete(embs, i, axis=0)
        m = float(np.max(others @ embs[i]))
        mark = ""
        if m < FLAG_SIM:
            mark = "  <-- FLAGGED (bad take?)"
            flagged.append(i)
        print(f"  {labels[i]:<12} {m:.3f}{mark}")
    return flagged


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--append", action="store_true",
                    help="add clips to the existing enrollment instead of replacing it")
    args = ap.parse_args()

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    cfg["root"] = str(ROOT)
    raw_dir = ROOT / cfg["voice_gate"]["paths"]["raw"]
    emb_dir = ROOT / cfg["voice_gate"]["paths"]["embeddings"]
    raw_dir.mkdir(parents=True, exist_ok=True)
    emb_dir.mkdir(parents=True, exist_ok=True)

    print("Loading speaker model (a few seconds)…")
    gate = VoiceGate(cfg)  # warm load; also gives us embed()

    plan = [(cond, instr, n) for cond, instr, nums in CONDITIONS for n in nums]
    print(f"\nEnrollment: {len(plan)} clips across 3 positions. "
          "Speak naturally — this is your everyday Jarvis voice.\n")

    clips, labels = [], []
    current_cond = None
    for cond, instr, n in plan:
        if cond != current_cond:
            current_cond = cond
            input(f"\n=== Condition {cond}: {instr}. Get in position, then press Enter. ===")
        wav = record_clip(PHRASES[n - 1])
        seq = sum(1 for l in labels if l.startswith(f"enr_{cond}_"))
        name = f"enr_{cond}_{seq:02d}"
        save_wav(raw_dir / f"{name}.wav", wav)
        clips.append(wav)
        labels.append(name)

    print("\nEmbedding all clips…")
    embs = np.stack([gate.embed(w) for w in clips])

    # Re-record any flagged clip until the table is clean (spec T3.3).
    while True:
        flagged = sanity_table(embs, labels)
        if not flagged:
            break
        for i in flagged:
            cond = labels[i].split("_")[1]
            phrase_idx = plan[i][2] - 1
            print(f"\nRe-recording {labels[i]} (condition {cond}):")
            wav = record_clip(PHRASES[phrase_idx])
            save_wav(raw_dir / f"{labels[i]}.wav", wav)
            embs[i] = gate.embed(wav)

    if args.append and (emb_dir / "enrolled.npy").exists():
        embs = np.vstack([np.load(emb_dir / "enrolled.npy"), embs])
        print(f"Appended — enrollment now {len(embs)} clips.")

    np.save(emb_dir / "enrolled.npy", embs.astype(np.float32))
    centroid = embs.mean(axis=0)
    centroid /= np.linalg.norm(centroid) + 1e-10
    np.save(emb_dir / "centroid.npy", centroid.astype(np.float32))
    print(f"\nWrote {emb_dir/'enrolled.npy'} shape {embs.shape} and centroid.npy.")
    print("Next: record one MORE test utterance now for the exit check…")

    ears.beep()
    wav, voiced_s = ears.record_utterance()
    if wav is not None and voiced_s >= 1.2:
        gate.enrolled = embs.astype(np.float32)   # score against what we just wrote
        s = gate.score(gate.embed(ears.trim_silence(wav)))
        verdict = "PASS" if s >= 0.45 else "FAIL — check mic/room and re-run"
        print(f"Exit check: fresh-utterance score {s:.3f} (need >= 0.45) → {verdict}")
    else:
        print("Exit check skipped (no usable audio) — re-run enroll.py to verify.")
    print("\nDone. Now run: python calibrate.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
