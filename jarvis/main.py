"""main.py — Jarvis pipeline with the v2 voice gate (spec T5).

State machine (spec §4.2):
IDLE -> LISTENING -> VERIFYING -> TRANSCRIBING -> THINKING -> SPEAKING -> IDLE
                        |-- gray -> CHALLENGE ("Say that again?") -> retry once
                        |-- reject -> REJECTED (silent/canned, log, NO API)

Everything hardware/API-touching is injected into Pipeline so the decision
flow is unit-testable headlessly (tests/test_pipeline.py).
With voice_gate.enabled: false, VERIFYING is a pass-through — v1 behavior.
"""

import json
import tempfile
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np
import yaml

from identity import GateResult, VoiceGate

ROOT = Path(__file__).resolve().parent
LOG = ROOT / "logs" / "voice_gate.log"
GRAMMAR = {"stop": "stop", "new topic": "new_topic", "go to sleep": "sleep"}

_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
              "seven": 7, "eight": 8, "nine": 9, "ten": 10, "fifteen": 15,
              "twenty": 20, "thirty": 30, "sixty": 60}


def parse_guest_command(text: str):
    """'guest mode for ten minutes' -> ('on', 10); 'end guest mode' -> ('off', 0);
    None if the utterance is not a guest command."""
    low = text.lower()
    if "guest mode" not in low:
        return None
    if any(w in low for w in ("end", "stop", "cancel", "off")):
        return ("off", 0)
    minutes = None
    for tok in low.replace("-", " ").split():
        if tok.isdigit():
            minutes = int(tok)
            break
        if tok in _NUM_WORDS:
            minutes = _NUM_WORDS[tok]
            break
    return ("on", minutes)


def load_config() -> dict:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    cfg["root"] = str(ROOT)
    return cfg


class RejectedRing:
    """Last 5 rejected WAVs, temp-dir storage, purged after 24 h (spec §5.3).
    Threshold-debugging aid only — never persisted anywhere else."""

    def __init__(self, cap: int = 5, ttl_s: float = 24 * 3600):
        self.dir = Path(tempfile.mkdtemp(prefix="jarvis_rej_"))
        self.cap, self.ttl_s = cap, ttl_s
        self.items: deque = deque()

    def add(self, wav: np.ndarray, now: float | None = None):
        now = time.time() if now is None else now
        path = self.dir / f"rej_{int(now*1000)}.npy"
        np.save(path, wav)
        self.items.append((now, path))
        while len(self.items) > self.cap:
            self.items.popleft()[1].unlink(missing_ok=True)
        while self.items and now - self.items[0][0] > self.ttl_s:
            self.items.popleft()[1].unlink(missing_ok=True)


class Pipeline:
    def __init__(self, cfg: dict, gate: VoiceGate | None = None, transcribe=None,
                 brain=None, guest_brain=None, speak=None, canned=None,
                 capture=None, clock=None, log_path: Path | None = None):
        self.cfg = cfg
        self.vg = cfg["voice_gate"]
        self.enabled = bool(self.vg["enabled"])
        self.gate = gate
        self._transcribe = transcribe
        self._brain = brain
        self._speak = speak or (lambda text: None)
        self._canned = canned or (lambda key: None)
        self._capture = capture or (lambda: (None, 0.0))
        self._clock = clock or time.monotonic
        self._brain_guest = guest_brain            # structural Q&A-only Brain (T6)
        self._log_path = log_path or LOG
        self._window_until = 0.0
        self._guest_until = 0.0
        self.rejected_ring = RejectedRing()

    # ── guest mode (spec §4.4 / T6) ──────────────────────────────────────

    def guest_active(self) -> bool:
        return self._clock() < self._guest_until

    def check_guest_expiry(self) -> bool:
        """Call each loop tick; announces expiry exactly once."""
        if self._guest_until and not self.guest_active():
            self._guest_until = 0.0
            self._canned("guest_off")
            return True
        return False

    # ── trust window (spec §4.3.4) ───────────────────────────────────────

    def window_active(self) -> bool:
        return self._clock() < self._window_until

    def _refresh_window(self):
        self._window_until = self._clock() + float(self.vg["trust_window_s"])

    # ── gate event log (spec §5.3) ───────────────────────────────────────

    def _log(self, decision: str, score: float, voiced_s: float, mode: str,
             wav: np.ndarray, transcript_taken: bool):
        rec = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "event": "verify",
            "score": None if score != score else round(score, 3),  # NaN -> null
            "decision": decision,
            "voiced_s": round(voiced_s, 1),
            "mode": mode,
            "window_active": self.window_active(),
            "wav_sha1": VoiceGate._wav_sha1(wav),
            "transcript_taken": transcript_taken,
        }
        # Hard schema rule: no transcript field EVER, and on any reject
        # transcript_taken is False (enforced by construction above).
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._log_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec

    # ── the VERIFYING state (spec §4.2 / §4.3) ───────────────────────────

    def verify_utterance(self, wav: np.ndarray, voiced_s: float,
                         require_hard: bool = False):
        """Gate one utterance, including replay check and single gray retry.
        require_hard=True disables soft/window paths (§4.3.6 always-hard ops).
        Returns (GateResult, effective_wav, effective_voiced_s) — after a
        successful gray retry the SECOND utterance is the accepted one."""
        if not self.enabled:
            return GateResult("accept_hard", float("nan"), "gate_disabled"), wav, voiced_s

        if self.gate.is_replay(wav):
            self._log("replay_block", float("nan"), voiced_s, "fresh", wav, False)
            return GateResult("replay_block", float("nan"), "replay_ledger_hit"), wav, voiced_s

        window = self.window_active() and not require_hard
        res = self.gate.verify(wav, voiced_s, window_active=window)

        if res.decision == "gray_retry" and not require_hard:
            self._log("gray_retry", res.score, voiced_s, "fresh", wav, False)
            self._canned("again")                      # local line, no API
            wav2, voiced2 = self._capture()            # ONE retry (§4.3.2)
            if wav2 is None:
                return GateResult("reject", res.score, "gray_retry_no_audio"), wav, voiced_s
            res2 = self.gate.verify(wav2, voiced2, window_active=False)
            if res2.decision == "accept_hard":
                return res2, wav2, voiced2             # accepted utterance = retry
            return GateResult("reject", res2.score, "gray_retry_failed"), wav2, voiced2
        if res.decision == "gray_retry":               # always-hard op: no retry
            return GateResult("reject", res.score, "hard_required"), wav, voiced_s
        return res, wav, voiced_s

    def handle_utterance(self, wav: np.ndarray, voiced_s: float) -> dict:
        """Full path for one captured utterance. Returns an outcome dict
        (for tests and the caller loop): {action, decision, reply?}."""
        res, wav, voiced_s = self.verify_utterance(wav, voiced_s)

        if res.decision == "replay_block":
            return {"action": "rejected", "decision": "replay_block"}

        if not res.accepted:
            # §4.3.5: too-short-to-embed inside the window may still run a
            # LOCAL command if it matches the grammar. Local STT only.
            if res.decision == "reject_short" and res.reason == "grammar_window_allowed":
                text = self._transcribe(wav).lower().strip(" .!,")
                cmd = GRAMMAR.get(text)
                if cmd:
                    self._log("accept_soft", res.score, voiced_s, "grammar", wav, True)
                    return {"action": "local_command", "command": cmd,
                            "decision": "accept_soft"}
            # Guest mode (T6): non-Tim voices get Q&A through the structurally
            # tool-stripped guest Brain. Transcription here is by the owner's
            # explicit, spoken, hard-verified grant — not a privacy breach.
            if self.guest_active() and self._brain_guest is not None:
                self._log("accept_soft", res.score, voiced_s, "guest", wav, True)
                reply = self._brain_guest.respond(self._transcribe(wav))
                self._speak(reply)
                return {"action": "answered", "decision": "accept_soft",
                        "tier": "guest", "reply": reply}
            self._log(res.decision, res.score, voiced_s, "fresh", wav, False)
            if self.vg["policy"]["unverified"] == "canned":
                self._canned("rejected")
            self.rejected_ring.add(wav)
            return {"action": "rejected", "decision": res.decision}

        # ACCEPTED — refresh window, ledger, adapt, then (and only then) STT.
        mode = "window" if res.used_soft else "fresh"
        if self.enabled:
            self._refresh_window()
            self.gate.register_accept_hash(wav)
            if res.decision == "accept_hard" and res.score == res.score:
                self.gate.maybe_adapt(self.gate.embed(wav), res.score)
        self._log(res.decision, res.score, voiced_s, mode, wav, True)

        text = self._transcribe(wav)
        low = text.lower().strip(" .!,")
        if low in GRAMMAR:
            return {"action": "local_command", "command": GRAMMAR[low],
                    "decision": res.decision}

        # Guest-mode control is an always-hard operation (§4.3.6 / §4.4):
        # a soft/window verification may not toggle it.
        gcmd = parse_guest_command(text)
        if gcmd is not None:
            if res.decision != "accept_hard":
                self._speak("Guest mode needs a fresh hard verification — say that again.")
                return {"action": "declined", "decision": res.decision}
            if gcmd[0] == "off":
                self._guest_until = 0.0
                self._canned("guest_off")
                return {"action": "guest_off", "decision": res.decision}
            max_min = int(self.vg["policy"]["guest_mode_max_min"])
            minutes = min(gcmd[1] or max_min, max_min)
            self._guest_until = self._clock() + minutes * 60
            self._speak(f"Guest mode on for {minutes} minutes.")
            return {"action": "guest_on", "minutes": minutes,
                    "decision": res.decision}

        reply = self._brain.respond(text)
        self._speak(reply)
        return {"action": "answered", "decision": res.decision, "reply": reply}

    # ── liveness challenge for destructive tools (spec T7) ───────────────

    def liveness_confirm(self, tool: str, args: dict) -> bool:
        """Wired as Brain.confirm_destructive. Random 4-digit spoken code;
        the reply must (a) HARD-verify, (b) not be a replay, (c) contain the
        code digits in order — all within 15 s. Any failure cancels."""
        from liveness import code_to_words, generate_code, transcript_matches_code

        if not self.enabled:
            # v1 fallback: plain spoken yes/no confirm (gate off = v1 behavior).
            self._speak(f"Confirm {tool}? Say yes to proceed.")
            wav, _ = self._capture()
            return wav is not None and \
                "yes" in self._transcribe(wav).lower()

        code = generate_code()
        self._speak(f"To confirm, say: {code_to_words(code)}")
        deadline = self._clock() + 15.0
        wav, voiced_s = self._capture()

        def fail(reason: str) -> bool:
            self._log_event("liveness", "liveness_fail", float("nan"),
                            voiced_s if wav is not None else 0.0,
                            wav, reason=reason)
            self._canned("cancelled")
            return False

        if wav is None or self._clock() > deadline:
            return fail("timeout")
        res, wav_eff, v_eff = self.verify_utterance(wav, voiced_s, require_hard=True)
        if res.decision == "replay_block":
            return fail("replay_block")
        if res.decision != "accept_hard":
            return fail(f"verify_{res.decision}")
        if not transcript_matches_code(self._transcribe(wav_eff), code):
            return fail("wrong_code")
        # Burn this reply so recording it buys an attacker nothing (T7 exit).
        self.gate.register_accept_hash(wav_eff)
        self._log_event("liveness", "liveness_pass", res.score, v_eff, wav_eff)
        return True

    def _log_event(self, event: str, decision: str, score: float,
                   voiced_s: float, wav, reason: str = ""):
        rec = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "event": event, "decision": decision,
            "score": None if score != score else round(score, 3),
            "voiced_s": round(voiced_s, 1),
            "reason": reason,
            "wav_sha1": VoiceGate._wav_sha1(wav) if wav is not None else None,
        }
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._log_path, "a") as f:
            f.write(json.dumps(rec) + "\n")


def run():  # pragma: no cover — hardware loop, exercised on the owner's machine
    import ears
    import stt
    import voice
    from brain import Brain

    cfg = load_config()
    gate = None
    if cfg["voice_gate"]["enabled"]:
        print("Warming voice gate…")
        gate = VoiceGate(cfg)                      # warm BEFORE wake loop (T5.1)
        t = gate.warm()
        print(f"Voice gate ready ({t:.1f}s load).")

    from brain import GUEST_TOOLSET
    guest_extra = ("\n\nYou may be serving a GUEST session: answer general "
                   "questions helpfully, and decline anything needing Tim's "
                   "tools or data with: \"That needs Tim.\"")
    pipe = Pipeline(
        cfg, gate=gate,
        transcribe=lambda w: stt.transcribe(w, cfg),
        brain=None,  # set below — Brain needs pipe.liveness_confirm (T7)
        guest_brain=Brain(cfg, allowed_tools=GUEST_TOOLSET, mcp_servers=[],
                          system_extra=guest_extra),
        speak=lambda t: voice.speak(t, cfg),
        canned=lambda k: voice.speak_canned(k, cfg),
        capture=lambda: ears.record_utterance(cfg["audio"]["vad_silence_ms"]))
    pipe._brain = Brain(cfg, confirm_destructive=pipe.liveness_confirm)

    print("Jarvis online. Press Enter to talk (push-to-talk), Ctrl-C to quit.")
    while True:
        pipe.check_guest_expiry()
        input()
        ears.beep()
        wav, voiced_s = ears.record_utterance(cfg["audio"]["vad_silence_ms"])
        if wav is None:
            continue
        out = pipe.handle_utterance(wav, voiced_s)
        if out["action"] == "local_command" and out["command"] == "sleep":
            print("Going to sleep.")
            break
        print(f"[{out['decision']}] {out.get('reply', out['action'])}")


if __name__ == "__main__":
    run()
