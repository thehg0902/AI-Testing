"""One-time (then cached) download of the ECAPA-TDNN speaker model.

Run:  python scripts/bootstrap_model.py
Exit criterion (spec T1): prints "model cached OK" twice in a row —
the second run must be a pure cache hit (no network needed).
"""

import sys
from pathlib import Path

# Project root = parent of scripts/, so the cache lands in models/ecapa/
ROOT = Path(__file__).resolve().parent.parent
SAVEDIR = ROOT / "models" / "ecapa"

try:
    from speechbrain.inference.speaker import EncoderClassifier  # speechbrain >= 1.0
except ImportError:  # older namespace (spec T1.2 fallback)
    from speechbrain.pretrained import EncoderClassifier


def main() -> int:
    clf = EncoderClassifier.from_hparams(
        source="speechbrain/spkrec-ecapa-voxceleb",
        savedir=str(SAVEDIR),
        run_opts={"device": "cpu"},
    )
    if clf is None:
        print("model load FAILED", file=sys.stderr)
        return 1
    print("model cached OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
