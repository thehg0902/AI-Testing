"""Headless tests for the T5 pipeline: VERIFYING state, trust window, gray
retry, replay, short-grammar path, log schema, and the enabled:false
pass-through. All hardware/API dependencies are injected fakes."""

import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from identity import EMB_DIM, GateResult  # noqa: E402
from main import Pipeline  # noqa: E402

WAV_A = (np.sin(np.linspace(0, 100, 16000)) * 0.3).astype(np.float32)
WAV_B = (np.sin(np.linspace(0, 200, 16000)) * 0.3).astype(np.float32)


class FakeGate:
    """Scripted gate: returns queued GateResults; records calls."""

    def __init__(self, results):
        self.results = list(results)
        self.registered, self.adapted = [], []
        self.ledger = set()

    def verify(self, wav, voiced_s, window_active):
        self.last_window_arg = window_active
        return self.results.pop(0)

    def is_replay(self, wav):
        import hashlib
        return hashlib.sha1(wav.tobytes()).hexdigest() in self.ledger

    def register_accept_hash(self, wav):
        import hashlib
        h = hashlib.sha1(wav.tobytes()).hexdigest()
        self.ledger.add(h)
        self.registered.append(h)

    def embed(self, wav):
        return np.zeros(EMB_DIM, dtype=np.float32)

    def maybe_adapt(self, emb, score):
        self.adapted.append(score)
        return False


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make_cfg(**vg_over):
    vg = {"enabled": True, "accept_threshold": 0.40, "reject_threshold": 0.28,
          "trust_window_s": 120, "min_voiced_s": 1.2, "min_embed_s": 0.8,
          "adaptive_enrollment": True, "adaptive_min_score": 0.55,
          "adaptive_max_per_day": 1,
          "policy": {"unverified": "silent", "guest_mode_max_min": 15},
          "paths": {"embeddings": "voiceprint/embeddings/", "raw": "voiceprint/raw/"}}
    vg.update(vg_over)
    return {"voice_gate": vg}


def make_pipe(tmp_path, gate, cfg=None, **kw):
    calls = {"canned": [], "spoken": [], "transcripts": 0}

    def transcribe(wav):
        calls["transcripts"] += 1
        return kw.pop("transcript", None) or calls.get("_tx", "what time is it")

    class FakeBrain:
        def respond(self, text):
            return f"answer to: {text}"

    pipe = Pipeline(cfg or make_cfg(), gate=gate,
                    transcribe=kw.get("transcribe", transcribe),
                    brain=FakeBrain(),
                    speak=lambda t: calls["spoken"].append(t),
                    canned=lambda k: calls["canned"].append(k),
                    capture=kw.get("capture", lambda: (None, 0.0)),
                    clock=kw.get("clock", Clock()),
                    log_path=tmp_path / "voice_gate.log")
    return pipe, calls


def read_log(tmp_path):
    p = tmp_path / "voice_gate.log"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


# ── accept path ──────────────────────────────────────────────────────────

def test_hard_accept_answers_and_registers(tmp_path):
    gate = FakeGate([GateResult("accept_hard", 0.53, "hard")])
    pipe, calls = make_pipe(tmp_path, gate)
    out = pipe.handle_utterance(WAV_A, 2.7)
    assert out["action"] == "answered" and out["decision"] == "accept_hard"
    assert calls["spoken"] == ["answer to: what time is it"]
    assert len(gate.registered) == 1 and gate.adapted == [0.53]
    assert pipe.window_active()
    rec = read_log(tmp_path)[-1]
    assert rec["decision"] == "accept_hard" and rec["transcript_taken"] is True
    assert rec["score"] == 0.53 and "transcript" not in rec


def test_trust_window_expiry(tmp_path):
    clock = Clock()
    gate = FakeGate([GateResult("accept_hard", 0.53, "hard")])
    pipe, _ = make_pipe(tmp_path, gate, clock=clock)
    pipe.handle_utterance(WAV_A, 2.7)
    assert pipe.window_active()
    clock.t += 119
    assert pipe.window_active()
    clock.t += 2                       # past trust_window_s=120
    assert not pipe.window_active()


# ── reject path ──────────────────────────────────────────────────────────

def test_reject_is_silent_no_api_no_transcript(tmp_path):
    gate = FakeGate([GateResult("reject", 0.11, "below_reject")])
    pipe, calls = make_pipe(tmp_path, gate)
    out = pipe.handle_utterance(WAV_A, 2.7)
    assert out == {"action": "rejected", "decision": "reject"}
    assert calls["spoken"] == [] and calls["canned"] == []       # silent policy
    assert calls["transcripts"] == 0                             # never transcribed
    rec = read_log(tmp_path)[-1]
    assert rec["transcript_taken"] is False and "transcript" not in rec
    assert len(pipe.rejected_ring.items) == 1                    # debug ring got it


def test_reject_canned_policy_speaks_local_line_only(tmp_path):
    gate = FakeGate([GateResult("reject", 0.11, "below_reject")])
    pipe, calls = make_pipe(tmp_path, gate, cfg=make_cfg(
        policy={"unverified": "canned", "guest_mode_max_min": 15}))
    pipe.handle_utterance(WAV_A, 2.7)
    assert calls["canned"] == ["rejected"] and calls["spoken"] == []


# ── gray zone (§4.3.2) ───────────────────────────────────────────────────

def test_gray_retry_succeeds_with_second_utterance(tmp_path):
    gate = FakeGate([GateResult("gray_retry", 0.33, "gray_zone"),
                     GateResult("accept_hard", 0.51, "hard")])
    pipe, calls = make_pipe(tmp_path, gate, capture=lambda: (WAV_B, 2.5))
    out = pipe.handle_utterance(WAV_A, 2.7)
    assert out["action"] == "answered" and out["decision"] == "accept_hard"
    assert calls["canned"] == ["again"]
    # The ACCEPTED (second) utterance is what enters the replay ledger:
    import hashlib
    assert gate.registered == [hashlib.sha1(WAV_B.tobytes()).hexdigest()]
    decisions = [r["decision"] for r in read_log(tmp_path)]
    assert decisions == ["gray_retry", "accept_hard"]


def test_gray_retry_fails_then_rejects_no_second_retry(tmp_path):
    gate = FakeGate([GateResult("gray_retry", 0.33, "gray_zone"),
                     GateResult("gray_retry", 0.35, "gray_zone")])  # still gray
    pipe, calls = make_pipe(tmp_path, gate, capture=lambda: (WAV_B, 2.5))
    out = pipe.handle_utterance(WAV_A, 2.7)
    assert out["action"] == "rejected"
    assert calls["canned"] == ["again"]      # exactly ONE retry prompt
    assert gate.results == []                # both scripted results consumed


# ── replay (§8.6) ────────────────────────────────────────────────────────

def test_replay_blocked_before_scoring(tmp_path):
    gate = FakeGate([GateResult("accept_hard", 0.53, "hard")])
    pipe, calls = make_pipe(tmp_path, gate)
    pipe.handle_utterance(WAV_A, 2.7)                 # accepted, hash registered
    out = pipe.handle_utterance(WAV_A, 2.7)           # exact same audio again
    assert out == {"action": "rejected", "decision": "replay_block"}
    assert calls["transcripts"] == 1                  # only the first one
    assert read_log(tmp_path)[-1]["decision"] == "replay_block"


# ── short utterances (§4.3.5) ────────────────────────────────────────────

def test_short_grammar_command_runs_locally(tmp_path):
    gate = FakeGate([GateResult("reject_short", float("nan"), "grammar_window_allowed")])
    pipe, calls = make_pipe(tmp_path, gate,
                            transcribe=lambda w: " Stop. ")
    out = pipe.handle_utterance(WAV_A, 0.5)
    assert out == {"action": "local_command", "command": "stop",
                   "decision": "accept_soft"}
    assert calls["spoken"] == []                      # no brain, no API


def test_short_non_grammar_rejected(tmp_path):
    gate = FakeGate([GateResult("reject_short", float("nan"), "grammar_window_allowed")])
    pipe, _ = make_pipe(tmp_path, gate, transcribe=lambda w: "delete everything")
    out = pipe.handle_utterance(WAV_A, 0.5)
    assert out["action"] == "rejected" and out["decision"] == "reject_short"
    rec = read_log(tmp_path)[-1]
    assert rec["score"] is None and rec["transcript_taken"] is False


# ── always-hard operations (§4.3.6) ──────────────────────────────────────

def test_require_hard_disables_window_and_retry(tmp_path):
    clock = Clock()
    gate = FakeGate([GateResult("accept_hard", 0.53, "hard"),
                     GateResult("gray_retry", 0.33, "gray_zone")])
    pipe, calls = make_pipe(tmp_path, gate, clock=clock)
    pipe.handle_utterance(WAV_A, 2.7)                 # opens the trust window
    res, _, _ = pipe.verify_utterance(WAV_B, 2.0, require_hard=True)
    assert gate.last_window_arg is False              # window not offered
    assert res.decision == "reject" and res.reason == "hard_required"
    assert calls["canned"] == []                      # no retry prompt either


# ── feature flag (spec §1.2 / T5.6) ──────────────────────────────────────

def test_disabled_gate_is_pure_passthrough(tmp_path):
    pipe, calls = make_pipe(tmp_path, gate=None, cfg=make_cfg(enabled=False))
    out = pipe.handle_utterance(WAV_A, 2.7)           # gate=None never touched
    assert out["action"] == "answered"
    assert calls["transcripts"] == 1
    assert read_log(tmp_path) == [] or all(
        r["decision"] != "reject" for r in read_log(tmp_path))


# ── log schema (§5.3) ────────────────────────────────────────────────────

def test_log_schema_fields(tmp_path):
    gate = FakeGate([GateResult("accept_hard", 0.53, "hard"),
                     GateResult("reject", 0.10, "below_reject")])
    pipe, _ = make_pipe(tmp_path, gate)
    pipe.handle_utterance(WAV_A, 2.7)
    pipe.handle_utterance(WAV_B, 1.9)
    for rec in read_log(tmp_path):
        assert set(rec) == {"ts", "event", "score", "decision", "voiced_s",
                            "mode", "window_active", "wav_sha1", "transcript_taken"}
        assert rec["decision"] in {"accept_hard", "accept_soft", "gray_retry",
                                   "reject", "reject_short", "replay_block"}
        if rec["decision"] in {"reject", "reject_short", "replay_block"}:
            assert rec["transcript_taken"] is False
