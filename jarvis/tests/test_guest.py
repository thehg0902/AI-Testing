"""T6 tests: structural tool removal for guest sessions, guest-mode
orchestration (hard-only enable, routing, expiry), spec §4.4 / T6."""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from brain import DESTRUCTIVE, FULL_TOOLSET, GUEST_TOOLSET, SANDBOX, Brain  # noqa: E402
from identity import GateResult  # noqa: E402
from main import Pipeline, parse_guest_command  # noqa: E402
from tests.test_pipeline import WAV_A, WAV_B, Clock, FakeGate, make_cfg, make_pipe  # noqa: E402


# ── structural enforcement (spec T6.1 / §8.9) ────────────────────────────

def test_guest_brain_has_no_file_or_system_tools():
    b = Brain({"brain": {"model": "m", "max_tokens": 10}},
              allowed_tools=GUEST_TOOLSET, mcp_servers=[])
    names = [s["name"] for s in b.tool_schemas()]
    assert names == ["web_fetch"]                       # Q&A surface only
    assert b.mcp_servers == []
    # No schema for any file/system tool is ever sent to the API:
    assert not set(names) & (set(FULL_TOOLSET) - {"web_fetch"})


def test_guest_dispatch_cannot_reach_ungranted_tools(tmp_path):
    SANDBOX.mkdir(exist_ok=True)
    victim = SANDBOX / "victim.txt"
    victim.write_text("important")
    try:
        b = Brain({"brain": {"model": "m", "max_tokens": 10}},
                  allowed_tools=GUEST_TOOLSET)
        out = b.dispatch("delete_sandbox_file", {"name": "victim.txt"})
        assert "not available" in out
        assert victim.exists(), "structural gate must prevent execution entirely"
    finally:
        victim.unlink(missing_ok=True)


def test_destructive_tool_requires_confirmation_even_for_owner(tmp_path):
    SANDBOX.mkdir(exist_ok=True)
    victim = SANDBOX / "victim2.txt"
    victim.write_text("x")
    try:
        denials = []
        b = Brain({"brain": {"model": "m", "max_tokens": 10}},
                  confirm_destructive=lambda t, a: denials.append(t) or False)
        out = b.dispatch("delete_sandbox_file", {"name": "victim2.txt"})
        assert "cancelled" in out and victim.exists()
        assert denials == ["delete_sandbox_file"]       # confirmer was consulted
        assert "delete_sandbox_file" in DESTRUCTIVE
    finally:
        victim.unlink(missing_ok=True)


# ── guest command parsing ────────────────────────────────────────────────

@pytest.mark.parametrize("text,expect", [
    ("Jarvis, guest mode for ten minutes", ("on", 10)),
    ("guest mode for 5 minutes please", ("on", 5)),
    ("Guest mode.", ("on", None)),
    ("End guest mode", ("off", 0)),
    ("turn guest mode off", ("off", 0)),
    ("what's the weather", None),
])
def test_parse_guest_command(text, expect):
    assert parse_guest_command(text) == expect


# ── orchestration (spec T6.2 exit criteria) ──────────────────────────────

class GuestBrainSpy:
    def __init__(self):
        self.asked = []

    def respond(self, text):
        self.asked.append(text)
        return "guest answer"


def guest_pipe(tmp_path, gate, clock):
    pipe, calls = make_pipe(tmp_path, gate, clock=clock)
    spy = GuestBrainSpy()
    pipe._brain_guest = spy
    return pipe, calls, spy


def test_hard_verified_owner_enables_guest_mode(tmp_path):
    clock = Clock()
    gate = FakeGate([GateResult("accept_hard", 0.55, "hard"),   # "guest mode…"
                     GateResult("reject", 0.08, "below_reject")])  # guest speaks
    pipe, calls, spy = guest_pipe(tmp_path, gate, clock)
    pipe._transcribe = lambda w: "guest mode for ten minutes"
    out = pipe.handle_utterance(WAV_A, 2.5)
    assert out["action"] == "guest_on" and out["minutes"] == 10
    assert pipe.guest_active()
    # Non-Tim voice now gets a Q&A answer through the guest brain:
    pipe._transcribe = lambda w: "who won the game last night"
    out2 = pipe.handle_utterance(WAV_B, 2.5)
    assert out2 == {"action": "answered", "decision": "accept_soft",
                    "tier": "guest", "reply": "guest answer"}
    assert spy.asked == ["who won the game last night"]


def test_guest_duration_capped_at_policy_max(tmp_path):
    gate = FakeGate([GateResult("accept_hard", 0.55, "hard")])
    pipe, _, _ = guest_pipe(tmp_path, gate, Clock())
    pipe._transcribe = lambda w: "guest mode for 60 minutes"
    out = pipe.handle_utterance(WAV_A, 2.5)
    assert out["minutes"] == 15                          # guest_mode_max_min


def test_soft_verified_voice_cannot_toggle_guest_mode(tmp_path):
    gate = FakeGate([GateResult("accept_soft", 0.33, "trust_window", used_soft=True)])
    pipe, _, _ = guest_pipe(tmp_path, gate, Clock())
    pipe._transcribe = lambda w: "guest mode for ten minutes"
    out = pipe.handle_utterance(WAV_A, 2.5)
    assert out["action"] == "declined" and not pipe.guest_active()


def test_non_owner_cannot_enable_guest_mode_while_locked(tmp_path):
    gate = FakeGate([GateResult("reject", 0.09, "below_reject")])
    pipe, calls, spy = guest_pipe(tmp_path, gate, Clock())
    out = pipe.handle_utterance(WAV_A, 2.5)
    assert out["action"] == "rejected" and not pipe.guest_active()
    assert spy.asked == []                               # never even transcribed


def test_owner_ends_guest_mode_early_and_expiry_announces_once(tmp_path):
    clock = Clock()
    gate = FakeGate([GateResult("accept_hard", 0.55, "hard"),
                     GateResult("accept_hard", 0.55, "hard")])
    pipe, calls, _ = guest_pipe(tmp_path, gate, clock)
    pipe._transcribe = lambda w: "guest mode for ten minutes"
    pipe.handle_utterance(WAV_A, 2.5)
    pipe._transcribe = lambda w: "end guest mode"
    out = pipe.handle_utterance(WAV_B, 2.5)
    assert out["action"] == "guest_off" and not pipe.guest_active()
    assert calls["canned"].count("guest_off") == 1

    # Auto-expiry path: re-enable (with FRESH audio — the replay ledger
    # correctly blocks re-used clips), let the clock run out.
    wav_c = (np.sin(np.linspace(0, 300, 16000)) * 0.3).astype(np.float32)
    gate.results = [GateResult("accept_hard", 0.55, "hard")]
    pipe._transcribe = lambda w: "guest mode for 5 minutes"
    pipe.handle_utterance(wav_c, 2.5)
    clock.t += 5 * 60 + 1
    assert pipe.check_guest_expiry() is True
    assert pipe.check_guest_expiry() is False            # announced exactly once
    assert calls["canned"].count("guest_off") == 2
