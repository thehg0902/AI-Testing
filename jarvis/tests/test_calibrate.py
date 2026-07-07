"""Unit tests for calibrate.sweep() and config threshold rewriting (spec T4)."""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from calibrate import sweep, write_thresholds  # noqa: E402


def test_sweep_well_separated_bands():
    rng = np.random.default_rng(1)
    genuine = np.clip(rng.normal(0.62, 0.05, 200), 0, 1)
    impostor = np.clip(rng.normal(0.12, 0.05, 200), 0, 1)
    r = sweep(genuine, impostor)
    assert r["reject_threshold"] < r["accept_threshold"]
    assert r["far_at_ta"] <= 0.01
    assert (genuine < r["reject_threshold"]).mean() <= 0.02
    assert r["genuine_accept_at_ta"] >= 0.95
    assert r["eer"] < 0.05


def test_sweep_overlapping_bands_raises_stop_rule():
    rng = np.random.default_rng(2)
    genuine = np.clip(rng.normal(0.40, 0.15, 200), 0, 1)
    impostor = np.clip(rng.normal(0.38, 0.15, 200), 0, 1)  # nearly same distribution
    with pytest.raises(RuntimeError, match="fix hardware|overlap"):
        sweep(genuine, impostor)


def test_sweep_places_ta_in_valley_with_gray_band():
    # Perfect separation: genuine all 0.8, impostor all 0.1.
    genuine, impostor = np.full(100, 0.8), np.full(100, 0.1)
    r = sweep(genuine, impostor)
    # Valley is (0.1, 0.8]; midpoint placement lands T_a mid-valley,
    # comfortably away from both bands, with a real gray band below it.
    assert 0.3 < r["accept_threshold"] < 0.6
    assert r["reject_threshold"] <= r["accept_threshold"] - 0.05
    assert (impostor >= r["accept_threshold"]).mean() <= 0.01     # FAR at T_a
    assert (genuine < r["reject_threshold"]).mean() <= 0.02       # FRR at T_r
    assert (genuine >= r["accept_threshold"]).mean() >= 0.95      # DoD hard-accept


def test_write_thresholds_preserves_comments(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "voice_gate:\n"
        "  enabled: false                # flips to true in T5\n"
        "  accept_threshold: 0.40        # PLACEHOLDER — overwritten by calibrate.py\n"
        "  reject_threshold: 0.28        # PLACEHOLDER — overwritten by calibrate.py\n"
        "  trust_window_s: 120\n")
    write_thresholds(cfg, 0.455, 0.31)
    text = cfg.read_text()
    assert "accept_threshold: 0.455   # measured by calibrate.py" in text
    assert "reject_threshold: 0.31   # measured by calibrate.py" in text
    assert "# flips to true in T5" in text          # unrelated comments intact
    assert "trust_window_s: 120" in text

    import yaml
    parsed = yaml.safe_load(text)
    assert parsed["voice_gate"]["accept_threshold"] == 0.455
    assert parsed["voice_gate"]["reject_threshold"] == 0.31
