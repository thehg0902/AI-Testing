"""Unit tests for identity.VoiceGate (spec T2.4).

Everything here runs WITHOUT the ECAPA model: decision rules, cosine math,
replay ledger, adaptive enrollment. The embed tests skip when models/ecapa
is absent (spec: "no model download in CI path").
"""

import sys
import time
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from identity import ADAPTIVE_CAP, EMB_DIM, VoiceGate  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MODEL_PRESENT = any((ROOT / "models" / "ecapa").glob("*.ckpt")) or \
    (ROOT / "models" / "ecapa" / "hyperparams.yaml").exists()


def unit(vec):
    v = np.asarray(vec, dtype=np.float32)
    return v / np.linalg.norm(v)


def make_cfg(tmp_path, **over):
    vg = {
        "accept_threshold": 0.40,
        "reject_threshold": 0.28,
        "trust_window_s": 120,
        "min_voiced_s": 1.2,
        "min_embed_s": 0.8,
        "adaptive_enrollment": True,
        "adaptive_min_score": 0.55,
        "adaptive_max_per_day": 1,
        "paths": {"embeddings": "voiceprint/embeddings/", "raw": "voiceprint/raw/"},
    }
    vg.update(over)
    return {"root": str(tmp_path), "voice_gate": vg}


def make_gate(tmp_path, enrolled=None, **over):
    gate = VoiceGate(make_cfg(tmp_path, **over), load_model=False)
    if enrolled is not None:
        gate.enrolled = np.stack([unit(e) for e in enrolled])
    return gate


class FixedEmbedGate(VoiceGate):
    """Gate whose embed() returns a preset vector — lets us drive verify()
    through every §4.3 branch without the model."""

    def __init__(self, cfg, emb):
        super().__init__(cfg, load_model=False)
        self._fixed = unit(emb)

    def embed(self, wav):
        return self._fixed


# ── cosine math (spec T2.4: hand-built vectors) ──────────────────────────

def test_score_is_max_cosine_over_all_refs(tmp_path):
    e1 = unit([1.0] + [0.0] * (EMB_DIM - 1))
    e2 = unit([0.0, 1.0] + [0.0] * (EMB_DIM - 2))
    gate = make_gate(tmp_path, enrolled=[e1, e2])
    # Probe 30° from e1, 60° from e2 in their plane -> max cosine = cos(30°)
    probe = unit(np.cos(np.pi / 6) * e1 + np.sin(np.pi / 6) * e2)
    assert gate.score(probe) == pytest.approx(np.cos(np.pi / 6), abs=1e-6)


def test_score_includes_adaptive_set(tmp_path):
    e1 = unit([1.0] + [0.0] * (EMB_DIM - 1))
    far = unit([0.0] * (EMB_DIM - 1) + [1.0])
    gate = make_gate(tmp_path, enrolled=[far])
    probe = e1
    assert gate.score(probe) < 0.01
    gate.adaptive = np.stack([e1])  # adaptive embedding matches the probe
    assert gate.score(probe) == pytest.approx(1.0, abs=1e-6)


def test_score_without_enrollment_raises(tmp_path):
    gate = make_gate(tmp_path)
    with pytest.raises(RuntimeError, match="enroll"):
        gate.score(unit(np.ones(EMB_DIM)))


# ── §4.3 decision branches via threshold injection ───────────────────────

def _branch_gate(tmp_path, target_score):
    """Gate whose verify() will compute exactly target_score."""
    e1 = np.zeros(EMB_DIM, dtype=np.float32)
    e1[0] = 1.0
    probe = np.zeros(EMB_DIM, dtype=np.float32)
    probe[0] = target_score
    probe[1] = np.sqrt(max(0.0, 1.0 - target_score**2))
    gate = FixedEmbedGate(make_cfg(tmp_path), unit(probe))
    gate.enrolled = np.stack([unit(e1)])
    return gate


WAV = np.zeros(16000 * 3, dtype=np.float32)  # dummy 3 s buffer; embed is stubbed


def test_rule1_hard_accept(tmp_path):
    r = _branch_gate(tmp_path, 0.50).verify(WAV, voiced_s=3.0, window_active=False)
    assert r.decision == "accept_hard" and r.accepted and not r.used_soft
    assert r.score == pytest.approx(0.50, abs=1e-5)


def test_rule1_boundary_exactly_at_accept_threshold(tmp_path):
    r = _branch_gate(tmp_path, 0.40).verify(WAV, voiced_s=3.0, window_active=False)
    assert r.decision == "accept_hard"  # s >= T_a is inclusive


def test_rule2_gray_zone_outside_window(tmp_path):
    r = _branch_gate(tmp_path, 0.34).verify(WAV, voiced_s=3.0, window_active=False)
    assert r.decision == "gray_retry" and not r.accepted


def test_rule3_reject_below_reject_threshold(tmp_path):
    r = _branch_gate(tmp_path, 0.10).verify(WAV, voiced_s=3.0, window_active=False)
    assert r.decision == "reject" and not r.accepted


def test_rule4_soft_accept_inside_window(tmp_path):
    r = _branch_gate(tmp_path, 0.34).verify(WAV, voiced_s=3.0, window_active=True)
    assert r.decision == "accept_soft" and r.accepted and r.used_soft


def test_rule4_window_does_not_rescue_below_reject(tmp_path):
    # "A score below T_r rejects even inside the window" (§4.3.4)
    r = _branch_gate(tmp_path, 0.10).verify(WAV, voiced_s=3.0, window_active=True)
    assert r.decision == "reject"


def test_rule5_short_outside_window_rejected(tmp_path):
    r = _branch_gate(tmp_path, 0.90).verify(WAV, voiced_s=0.5, window_active=False)
    assert r.decision == "reject_short" and np.isnan(r.score)
    assert r.reason == "short_outside_window"


def test_rule5_short_embeddable_inside_window_soft_checks(tmp_path):
    # 0.8 <= voiced < 1.2 inside window -> soft check on the embedding
    r = _branch_gate(tmp_path, 0.34).verify(WAV, voiced_s=1.0, window_active=True)
    assert r.decision == "accept_soft" and r.used_soft
    r = _branch_gate(tmp_path, 0.10).verify(WAV, voiced_s=1.0, window_active=True)
    assert r.decision == "reject"


def test_rule5_too_short_to_embed_inside_window_signals_grammar_path(tmp_path):
    r = _branch_gate(tmp_path, 0.90).verify(WAV, voiced_s=0.5, window_active=True)
    assert r.decision == "reject_short"
    assert r.reason == "grammar_window_allowed"  # caller may run §4.3.5 grammar check


# ── replay ledger (spec T2: round-trip) ──────────────────────────────────

def test_replay_ledger_roundtrip_and_persistence(tmp_path):
    gate = make_gate(tmp_path)
    wav = np.sin(np.linspace(0, 440 * 2 * np.pi, 16000)).astype(np.float32) * 0.3
    assert not gate.is_replay(wav)
    gate.register_accept_hash(wav)
    assert gate.is_replay(wav)
    # A different clip is not a replay
    assert not gate.is_replay(wav * 0.5)
    # Persisted: a fresh gate instance sees the same ledger
    gate2 = make_gate(tmp_path)
    assert gate2.is_replay(wav)


def test_replay_ledger_caps_at_200(tmp_path):
    gate = make_gate(tmp_path)
    rng = np.random.default_rng(0)
    clips = [rng.standard_normal(1600).astype(np.float32) * 0.1 for _ in range(205)]
    for c in clips:
        gate.register_accept_hash(c)
    assert len(gate._ledger) == 200
    assert not gate.is_replay(clips[0])   # oldest evicted
    assert gate.is_replay(clips[-1])      # newest kept


# ── adaptive enrollment (spec T2.5) ──────────────────────────────────────

def test_adapt_requires_high_score_and_flag(tmp_path):
    gate = make_gate(tmp_path)
    emb = unit(np.ones(EMB_DIM))
    assert not gate.maybe_adapt(emb, score=0.54)          # below adaptive_min_score
    assert gate.maybe_adapt(emb, score=0.56)              # confident accept adapts
    gate2 = make_gate(tmp_path, adaptive_enrollment=False)
    assert not gate2.maybe_adapt(emb, score=0.99)         # feature off


def test_adapt_at_most_once_per_24h_and_fifo_cap(tmp_path):
    gate = make_gate(tmp_path)
    t0 = time.time()
    emb = unit(np.ones(EMB_DIM))
    assert gate.maybe_adapt(emb, 0.9, now=t0)
    assert not gate.maybe_adapt(emb, 0.9, now=t0 + 3600)          # same day: no
    # 12 successive days -> FIFO capped at 10
    for day in range(1, 13):
        v = np.zeros(EMB_DIM)
        v[day] = 1.0
        assert gate.maybe_adapt(unit(v), 0.9, now=t0 + day * 25 * 3600)
    assert gate.adaptive.shape == (ADAPTIVE_CAP, EMB_DIM)
    # Persisted across restart
    gate2 = make_gate(tmp_path)
    assert gate2.adaptive.shape == (ADAPTIVE_CAP, EMB_DIM)


# ── embedding (skipped when the model is not cached — spec T2.4) ─────────

@pytest.mark.skipif(not MODEL_PRESENT, reason="models/ecapa not cached on this machine")
def test_embed_shape_determinism_and_speed(tmp_path):
    gate = make_gate(tmp_path)
    rng = np.random.default_rng(7)
    wav = (rng.standard_normal(16000 * 3) * 0.05).astype(np.float32)  # 3 s
    t0 = time.monotonic()
    e1 = gate.embed(wav)
    dt = time.monotonic() - t0
    e2 = gate.embed(wav)
    assert e1.shape == (EMB_DIM,)
    assert np.linalg.norm(e1) == pytest.approx(1.0, abs=1e-5)
    assert np.array_equal(e1, e2), "same WAV must embed bit-identically"
    print(f"\nembed() on 3 s clip: {dt*1000:.0f} ms (target <= 300 ms on owner machine)")
