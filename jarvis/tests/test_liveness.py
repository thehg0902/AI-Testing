"""T7 tests: liveness code parsing and the destructive-confirm flow."""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from identity import GateResult  # noqa: E402
from liveness import (code_to_words, extract_digits, generate_code,  # noqa: E402
                      transcript_matches_code)
from tests.test_pipeline import WAV_A, WAV_B, Clock, FakeGate, make_pipe  # noqa: E402


# ── code + transcript matching ───────────────────────────────────────────

def test_generate_code_shape_and_words():
    code = generate_code()
    assert len(code) == 4 and code.isdigit()
    assert code_to_words("4182") == "four one eight two"


@pytest.mark.parametrize("transcript,ok", [
    ("four one eight two", True),
    ("Four, one, eight... two!", True),
    ("4182", True),
    ("41 82", True),
    ("uh, four one eight two, I think", True),
    ("four one eight", False),                 # incomplete
    ("two eight one four", False),             # wrong order
    ("four one nine two", False),              # wrong digit
    ("", False),
])
def test_transcript_matches_code_variants(transcript, ok):
    assert transcript_matches_code(transcript, "4182") is ok


def test_extract_digits_handles_homophones():
    # Whisper sometimes writes "oh" for zero and "for/to" for four/two.
    assert extract_digits("oh for one to") == "0412"


# ── the confirm flow (spec T7 exit criteria) ─────────────────────────────

def liveness_pipe(tmp_path, gate, reply_wav, reply_transcript, clock=None):
    pipe, calls = make_pipe(tmp_path, gate, clock=clock or Clock(),
                            capture=lambda: (reply_wav, 2.0))
    spoken_code = {}

    def transcribe(wav):
        code = spoken_code.get("code", "")   # empty before any challenge spoken
        return reply_transcript(code) if callable(reply_transcript) \
            else reply_transcript
    pipe._transcribe = transcribe

    orig_speak = pipe._speak

    def speak(text):
        if text.startswith("To confirm, say: "):
            words = text.removeprefix("To confirm, say: ")
            spoken_code["code"] = extract_digits(words)
        orig_speak(text)
    pipe._speak = speak
    return pipe, calls, spoken_code


def test_owner_completes_liveness_with_correct_code(tmp_path):
    gate = FakeGate([GateResult("accept_hard", 0.57, "hard")])
    pipe, calls, _ = liveness_pipe(
        tmp_path, gate, WAV_A, lambda code: code_to_words(code))
    assert pipe.liveness_confirm("delete_sandbox_file", {"name": "x"}) is True
    # The code reply is burned into the replay ledger (T7 exit: replaying a
    # previous code attempt must be blocked):
    assert len(gate.registered) == 1
    gate.results = [GateResult("accept_hard", 0.57, "hard")]
    assert pipe.liveness_confirm("delete_sandbox_file", {"name": "x"}) is False
    assert calls["canned"][-1] == "cancelled"


def test_wrong_code_cancels(tmp_path):
    gate = FakeGate([GateResult("accept_hard", 0.57, "hard")])
    pipe, calls, _ = liveness_pipe(tmp_path, gate, WAV_A, "nine nine nine nine")
    assert pipe.liveness_confirm("delete_sandbox_file", {}) is False
    assert calls["canned"] == ["cancelled"]
    assert gate.registered == []               # nothing burned on failure


def test_family_member_speaking_correct_code_is_rejected(tmp_path):
    gate = FakeGate([GateResult("reject", 0.12, "below_reject")])
    pipe, calls, _ = liveness_pipe(
        tmp_path, gate, WAV_B, lambda code: code_to_words(code))
    assert pipe.liveness_confirm("delete_sandbox_file", {}) is False


def test_soft_window_verification_is_not_enough_for_liveness(tmp_path):
    clock = Clock()
    gate = FakeGate([GateResult("accept_hard", 0.57, "hard"),      # opens window
                     GateResult("gray_retry", 0.33, "gray_zone")])  # code reply gray
    pipe, calls, _ = liveness_pipe(
        tmp_path, gate, WAV_B, lambda code: code_to_words(code), clock=clock)
    pipe._brain = type("B", (), {"respond": lambda s, t: "ok"})()
    pipe.handle_utterance(WAV_A, 2.5)          # window now active
    # Always-hard: the gray reply is rejected outright, no retry, no window.
    assert pipe.liveness_confirm("delete_sandbox_file", {}) is False


def test_no_reply_times_out_and_cancels(tmp_path):
    gate = FakeGate([])
    pipe, calls = make_pipe(tmp_path, gate, capture=lambda: (None, 0.0))
    assert pipe.liveness_confirm("delete_sandbox_file", {}) is False
    assert calls["canned"] == ["cancelled"]


def test_gate_disabled_falls_back_to_v1_yes_confirm(tmp_path):
    from tests.test_pipeline import make_cfg
    pipe, calls = make_pipe(tmp_path, gate=None, cfg=make_cfg(enabled=False),
                            capture=lambda: (WAV_A, 1.0))
    pipe._transcribe = lambda w: "Yes, go ahead."
    assert pipe.liveness_confirm("delete_sandbox_file", {}) is True
    pipe._transcribe = lambda w: "no way"
    assert pipe.liveness_confirm("delete_sandbox_file", {}) is False