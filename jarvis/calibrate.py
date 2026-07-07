"""calibrate.py — measure thresholds, never guess them (spec T4).

Inputs (all local, spec T4.1–T4.2):
  voiceprint/genuine/*.wav          ~40 fresh owner utterances (NOT enrollment clips)
  voiceprint/impostor/family/*.wav  consenting family members reading prompts
  voiceprint/impostor/media/*.wav   podcast/YouTube voices played at the real mic
  voiceprint/impostor/tts/*.wav     Jarvis's own Piper voice

Usage:
  python calibrate.py --record-genuine 40   # guided fresh-clip recording
  python calibrate.py                       # score, sweep, report, write config

Stop-rule (spec T4.3): if no threshold pair satisfies FAR<=1% / FRR<=2% with
T_r < T_a, calibration FAILS LOUDLY — fix the mic/room, don't force numbers.
"""

import argparse
import re
import sys
import wave
from pathlib import Path

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parent
FAR_MAX = 0.01   # impostor accept ceiling at accept_threshold (hard)
FRR_MAX = 0.02   # genuine reject ceiling at reject_threshold


def load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as f:
        assert f.getframerate() == 16000 and f.getnchannels() == 1, \
            f"{path.name}: need 16 kHz mono (got {f.getframerate()} Hz, {f.getnchannels()} ch)"
        pcm = np.frombuffer(f.readframes(f.getnframes()), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0


def sweep(scores_g: np.ndarray, scores_i: np.ndarray,
          far_max: float = FAR_MAX, frr_soft_max: float = FRR_MAX,
          frr_hard_max: float = 0.05, min_gray: float = 0.05):
    """Pure threshold selection (unit-tested). Returns dict or raises RuntimeError.

    T_a must simultaneously keep impostors out (FAR <= 1%) and keep genuine
    hard-accept >= 95% (FRR at T_a <= 5%, the DoD G-1 requirement) — the set
    of t satisfying both is the "valley" between the two score bands; we take
    its midpoint for symmetric drift margin. If the valley is empty the bands
    overlap: stop-rule, fix hardware (spec T4.3).

    T_r is then the highest t with genuine FRR <= 2% that still leaves a real
    gray band (>= min_gray) below T_a.
    """
    grid = np.round(np.arange(0.0, 1.0001, 0.005), 3)
    far = np.array([(scores_i >= t).mean() for t in grid])
    frr = np.array([(scores_g < t).mean() for t in grid])

    eer_idx = int(np.argmin(np.abs(far - frr)))
    eer = float((far[eer_idx] + frr[eer_idx]) / 2)

    valley = grid[(far <= far_max) & (frr <= frr_hard_max)]
    if len(valley) == 0:
        raise RuntimeError(
            "score bands overlap — no threshold keeps FAR <= "
            f"{far_max:.0%} while accepting >= {1-frr_hard_max:.0%} of genuine "
            "clips; mic/room quality problem: fix hardware, do not force thresholds")
    t_a = round(float((valley.min() + valley.max()) / 2), 3)

    ok_r = grid[(frr <= frr_soft_max) & (grid <= t_a - min_gray)]
    if len(ok_r) == 0:  # t=0 always has FRR 0, so this only fires on degenerate grids
        raise RuntimeError("no reject threshold below the gray band — fix hardware")
    t_r = float(ok_r.max())
    return {
        "accept_threshold": t_a,
        "reject_threshold": t_r,
        "eer": eer,
        "genuine_accept_at_ta": float((scores_g >= t_a).mean()),
        "far_at_ta": float((scores_i >= t_a).mean()),
        "impostor_reject_at_tr": float((scores_i < t_r).mean()),
    }


def ascii_hist(scores: np.ndarray, lo=0.0, hi=1.0, bins=20, width=40) -> str:
    counts, edges = np.histogram(scores, bins=bins, range=(lo, hi))
    peak = max(1, counts.max())
    return "\n".join(
        f"  {edges[i]:.2f}–{edges[i+1]:.2f} {'#' * int(width * counts[i] / peak):<{width}} {counts[i]}"
        for i in range(bins) if counts[i])


def write_thresholds(config_path: Path, t_a: float, t_r: float):
    """Rewrite the two threshold lines in place, preserving all comments."""
    text = config_path.read_text()
    text = re.sub(r"(accept_threshold:\s*)[\d.]+(\s*#?.*)",
                  rf"\g<1>{t_a}   # measured by calibrate.py", text, count=1)
    text = re.sub(r"(reject_threshold:\s*)[\d.]+(\s*#?.*)",
                  rf"\g<1>{t_r}   # measured by calibrate.py", text, count=1)
    config_path.write_text(text)


def record_genuine(n: int):
    import ears
    gdir = ROOT / "voiceprint" / "genuine"
    gdir.mkdir(parents=True, exist_ok=True)
    print(f"Recording {n} fresh utterances. Mix it up: 20 desk / 10 relaxed /\n"
          "10 across-room, vary length 1.5–8 s, include 5 fast/mumbled takes.\n"
          "Say anything you'd actually say to Jarvis.")
    from enroll import save_wav  # same WAV writer, no duplication
    i = len(list(gdir.glob("gen_*.wav")))
    while i < n:
        input(f"\n[{i+1}/{n}] Press Enter, then speak after the beep…")
        ears.beep()
        wav, voiced_s = ears.record_utterance()
        if wav is None or voiced_s < 1.2:
            print("  ✗ too short/quiet — again")
            continue
        save_wav(gdir / f"gen_{i:03d}.wav", ears.trim_silence(wav))
        print(f"  ✓ saved ({voiced_s:.1f} s voiced)")
        i += 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--record-genuine", type=int, metavar="N", default=0)
    args = ap.parse_args()
    if args.record_genuine:
        record_genuine(args.record_genuine)
        return 0

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    cfg["root"] = str(ROOT)
    from identity import VoiceGate
    print("Loading speaker model…")
    gate = VoiceGate(cfg)
    if gate.enrolled.size == 0:
        print("No enrollment found — run enroll.py first.", file=sys.stderr)
        return 1
    gate.adaptive = np.empty((0, 192), dtype=np.float32)  # calibrate vs canon only

    def score_dir(d: Path) -> np.ndarray:
        return np.array([gate.score(gate.embed(load_wav(p)))
                         for p in sorted(d.glob("*.wav"))])

    gdir = ROOT / "voiceprint" / "genuine"
    idir = ROOT / "voiceprint" / "impostor"
    scores_g = score_dir(gdir)
    sources = {p.name: score_dir(p) for p in sorted(idir.iterdir()) if p.is_dir()}
    scores_i = np.concatenate(list(sources.values())) if sources else np.array([])

    if len(scores_g) < 30 or len(scores_i) < 40:
        print(f"Not enough data (genuine={len(scores_g)}, need ~40; "
              f"impostor={len(scores_i)}, need >=40). Collect per spec T4.", file=sys.stderr)
        return 1

    try:
        r = sweep(scores_g, scores_i)
    except RuntimeError as e:
        print(f"CALIBRATION FAILED: {e}", file=sys.stderr)
        return 2

    lines = [
        "# Voice gate calibration report", "",
        f"Genuine clips: {len(scores_g)} · Impostor clips: {len(scores_i)}",
        f"EER: {r['eer']:.3%}", "",
        f"**accept_threshold (T_a) = {r['accept_threshold']}** — FAR {r['far_at_ta']:.2%} (target <= 1%)",
        f"**reject_threshold (T_r) = {r['reject_threshold']}** — genuine FRR at T_r "
        f"{(scores_g < r['reject_threshold']).mean():.2%} (target <= 2%)",
        f"Genuine hard-accept rate at T_a: {r['genuine_accept_at_ta']:.2%} (DoD needs >= 95%)", "",
        "## Per-impostor-source reject rates",
    ]
    for name, s in sources.items():
        lines.append(f"- {name}: reject at T_r {(s < r['reject_threshold']).mean():.1%} · "
                     f"reject at T_a {(s < r['accept_threshold']).mean():.1%} (n={len(s)})")
    lines += ["", "## Genuine score distribution", "```", ascii_hist(scores_g), "```",
              "", "## Impostor score distribution", "```", ascii_hist(scores_i), "```"]
    report = ROOT / "voiceprint" / "calibration_report.md"
    report.write_text("\n".join(lines) + "\n")
    write_thresholds(ROOT / "config.yaml", r["accept_threshold"], r["reject_threshold"])

    print("\n".join(lines[:10]))
    print(f"\nReport: {report}\nThresholds written to config.yaml.")
    tts = sources.get("tts")
    if tts is not None and (tts >= r["reject_threshold"]).any():
        print("WARNING: a Jarvis-TTS clip scored above T_r — self-echo immunity "
              "NOT clean; investigate before T5.", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
