# Jarvis v2 — Voice Lock

Implementation of `JARVIS-v2.md` (speaker verification gate). All build tasks
T1–T7 are implemented and unit-tested; T8 (Eagle pre-gate) is a stretch task
deliberately deferred per spec.

## What is verified where

**Verified in this repo (headless, `pytest tests/` — 63 tests):**
- Every §4.3 decision branch: hard/soft accept, gray-zone single retry,
  reject, short-utterance rules, trust-window expiry, always-hard operations
- Replay ledger round-trip, 200-hash cap, persistence
- Adaptive enrollment: confidence bar, 24 h rate limit, FIFO cap of 10
- Threshold calibration math: valley-midpoint T_a, gray band, hardware stop-rule
- Log schema §5.3: reject lines never carry a transcript
- Guest mode: structural tool removal (a guest Brain physically has no
  file/system tool schemas), hard-only toggle, duration cap, expiry
- Liveness challenge: correct/wrong/replayed code, impostor speaking a
  correct code, timeout, gate-off v1 fallback
- `voice_gate.enabled: false` = pure v1 pass-through (rollback path, §9)

**Requires the owner's machine (mic + voices) — the install-day runbook:**
1. `pip install torch==2.12.1 torchaudio==2.11.0 --index-url https://download.pytorch.org/whl/cpu`
   then `pip install -r requirements.txt`
2. `python scripts/bootstrap_model.py` twice — must print `model cached OK`
   both times (second run is the offline cache-hit check). *This step needs
   huggingface.co access, which the CI build environment does not have.*
3. `python enroll.py` — 25 guided clips across 3 distances (~15 min)
4. `python calibrate.py --record-genuine 40`, collect impostor clips into
   `voiceprint/impostor/{family,media,tts}/` (family with consent), then
   `python calibrate.py` — writes measured thresholds into `config.yaml`;
   refuses to proceed if the score bands overlap (fix mic/room, never force)
5. `python main.py` — daily-driver; then run the §7 acceptance matrix
   (G-1..G-3, I-1..I-5, S-1..S-4) and record `voiceprint/acceptance_report.md`

After ANY mic or room change: `python enroll.py --append` + `python calibrate.py`.

## Layout

```
identity.py      VoiceGate: embed / score / verify (§4.3) / adapt / replay ledger
enroll.py        guided 25-clip enrollment, sanity table, --append
calibrate.py     threshold measurement, EER report, config writer, stop-rule
main.py          Pipeline: VERIFYING state, trust window, guest mode, liveness
liveness.py      4-digit spoken challenge (codes, digit-variant matching)
brain.py         Claude tool loop with STRUCTURAL allowed_tools (guest = web only)
ears.py / stt.py / voice.py   v1 shims: capture+VAD / faster-whisper / local TTS
scripts/bootstrap_model.py    one-time ECAPA download into models/ecapa/
tests/           63 headless tests (pytest)
```

## Privacy & security posture (spec §2, honest limitations)

- Rejected speakers are never transcribed; their audio never leaves the
  machine; only score/duration/hash are logged.
- Voiceprints, raw clips, and models are gitignored — never in version control.
- Exact replays of accepted audio are blocked; a **novel** recording or
  real-time voice clone of the owner can pass the gate — that is why
  destructive operations additionally require the random liveness code, and
  money/production stay outside voice scope entirely.
