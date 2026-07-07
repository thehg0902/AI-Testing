# JARVIS-v2.md — Voice Lock · Execution Spec v2.0
**Owner:** Tim Chang · Studio Sol
**Feature:** Jarvis responds to Tim's voice and Tim's voice only. Everyone and everything else — family, guests, the TV, YouTube, Jarvis's own speaker output — is rejected before a single token reaches the API.
**Audience:** This document is a work order for an executing agent (Claude Code). Every task has exact files, steps, skeletons, and a testable exit criterion. Execute tasks in order. Do not skip gates.
**Prerequisite:** Jarvis v1 complete through Phase 4 (hands-free loop working). See `Jarvis.md`.

---

## 0. Mission & scope

v2.0 adds exactly one capability: **speaker verification** (a "voice gate") inserted into the existing pipeline. Every captured utterance is biometrically scored against Tim's enrolled voiceprint *before* transcription. Pass → normal v1 behavior. Fail → silent rejection, logged, zero API calls.

Secondary deliverables that fall out of the same system: verified-identity privilege tiers (locked / guest mode), a liveness challenge for destructive commands, and self-echo immunity (Jarvis ignores its own TTS voice — the free foundation for barge-in in v2.1).

Out of scope for v2.0: everything in §10.

---

## 1. Invariants for the executing agent (read before writing code)

1. **Do not weaken v1 security.** All rules in `Jarvis.md` §3 remain in force: allowlisted tools, sandbox cwd, PreToolUse deny-hooks, spoken confirm, never `bypassPermissions`.
2. **Feature flag everything.** All v2 behavior lives behind `voice_gate.enabled` in `config.yaml`. Setting it `false` must restore exact v1 behavior. This is the rollback path (§9).
3. **Branch & commit discipline.** Work on branch `v2-voice-gate`. One commit per task (T1–T8), message format `v2/T<n>: <summary>`. Run the task's exit criterion before committing.
4. **Owner review rule.** Tim reads and can explain every line before merge. Keep modules small, commented, no cleverness.
5. **Pin everything.** Every new dependency goes into `requirements.txt` with an exact version captured at install time (`pip freeze` the new packages).
6. **Privacy rule.** Rejected speakers are never transcribed. Their audio is not sent anywhere. Only a score, duration, and hash are logged (§5.3).
7. **Verify library APIs at build time.** Exact import paths and model IDs below were verified 2026-07-06; re-check each project's README on install day (§11) and adapt mechanically if a namespace moved. Do not change the architecture.

---

## 2. Threat model — what a voice lock is and is not (honest framing)

**What it IS:** a *household access filter* and convenience-grade identity layer. It reliably stops: family members and guests issuing commands, background media ("Jarvis" said on a YouTube video), cross-talk, accidental triggers, and Jarvis reacting to its own speaker output.

**What it is NOT:** cryptographic authentication. Two attacks defeat naive speaker verification and the design must assume they exist:

- **Replay:** a recording of Tim's real voice played at the mic. Countermeasure in v2.0: duplicate-audio fingerprint blocking (stops re-use of any previously-accepted clip) — but a *novel* recording of Tim will pass. Accepted, documented limitation.
- **Voice cloning (2026 reality):** consumer TTS can clone a voice from seconds of audio. A motivated attacker with samples of Tim's voice can synthesize passing audio. Countermeasure in v2.0: the **liveness challenge** — for destructive-tier commands Jarvis speaks a random 4-digit code and Tim must repeat it, verified. This defeats replays and pre-rendered clones and raises the bar to real-time cloning. Full ML anti-spoofing (e.g., AASIST-class deepfake detectors) is deferred to v2.1.

**Design consequence:** the voice gate *filters access*; it does not *replace* v1's confirmation safety net. Anything irreversible keeps the spoken-confirm rule AND gains the liveness code. Money movement and production deploys stay outside voice scope entirely.

---

## 3. Technology decision (audited)

| Option | What it is | Verdict |
|---|---|---|
| **A. SpeechBrain ECAPA-TDNN** — `speechbrain/spkrec-ecapa-voxceleb` (Hugging Face) | The open-source standard for speaker verification. Pretrained on VoxCeleb 1+2, 192-dim embeddings, cosine-similarity scoring, runs on CPU, pip-installable, no gated access. | **CHOSEN.** Best accuracy-to-effort ratio; full local control of thresholds, storage, and adaptation. |
| B. Picovoice Eagle | On-device speaker recognition from the Porcupine vendor; streaming scores, tiny footprint. | Strong alternative; keep as **T8 stretch** for wake-word-level pre-gating. Verify current free-tier terms at console.picovoice.ai before adopting. |
| C. Resemblyzer | Older GE2E d-vector library, very simple API. | Rejected as primary: lower accuracy, low maintenance. Acceptable emergency fallback only. |
| D. pyannote / NeMo TitaNet | Excellent models. | Rejected: gated HF access (pyannote) / heavy dependency (NeMo). Not worth it for one speaker. |

**Frozen defaults:** model = ECAPA-TDNN · sample rate = 16 kHz mono float32 (already what the v1 VAD/whisper path produces — zero audio-format conversion work) · similarity = cosine · decision score = **max cosine similarity between the utterance embedding and every enrolled embedding** (handles multi-condition enrollment naturally; centroid similarity is logged for diagnostics only).

New dependencies: `torch` + `torchaudio` (CPU wheels: `pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu`), `speechbrain`. First run downloads the ~80 MB model from Hugging Face into `models/ecapa/` — needs internet once, cached forever.

---

## 4. Architecture

### 4.1 Updated pipeline

```
[MIC] ─► WAKE WORD ─► LISTEN+VAD ─► ★VOICE GATE★ ─► STT ─► BRAIN ─► TTS ─► [SPKR]
        (Porcupine)   (capture      (ECAPA embed +   (only if     (Agent SDK)
                       utterance     cosine vs        ACCEPTED)
                       @16kHz)       voiceprint)
```

**Ordering rationale (do not reorder):** verification runs on the **raw captured audio, before STT**. Three reasons: (1) privacy — an impostor's words are never transcribed; (2) cost — zero whisper/API compute on rejected audio; (3) security — the transcript of a rejected speaker never exists to be mishandled.

### 4.2 Updated state machine (`main.py`)

```
IDLE ──wake──► LISTENING ──VAD stop──► VERIFYING ──accept──► TRANSCRIBING ─► THINKING ─► SPEAKING ─► IDLE
                                          │
                                          ├─ gray zone ──► CHALLENGE ("Say that again?") ─► VERIFYING (retry, once)
                                          │
                                          └─ reject ──► REJECTED (silent or canned local line; log; NO API) ─► IDLE
```

### 4.3 Decision rules (deterministic — implement exactly)

Let `s` = max cosine similarity vs enrolled set; `T_a` = accept threshold; `T_r` = reject threshold (`T_r < T_a`).

1. `s ≥ T_a` → **ACCEPT (hard verify)**. Start/refresh the trust window.
2. `T_r ≤ s < T_a` → **GRAY** → speak local line "Say that again?" and retry verification once on the new utterance. New `s ≥ T_a` → accept; else → reject. Max one retry per interaction.
3. `s < T_r` → **REJECT**. Behavior per `voice_gate.policy.unverified`: `silent` (default) or `canned` (local TTS: "I only answer to Tim." — never via API).
4. **Trust window (soft mode):** for `trust_window_s` seconds (default 120) after a hard accept, follow-up utterances are accepted at `s ≥ T_r` (soft verify). A score below `T_r` rejects even inside the window. Every accept refreshes the window.
5. **Short utterances:** voiced audio `< min_voiced_s` (default 1.2 s) cannot be reliably embedded. Rule: inside the trust window, short utterances that match the local-command grammar (`stop`, `new topic`, `go to sleep`) are allowed on soft check when embeddable (≥ 0.8 s) or on grammar-match alone below that. Outside the trust window, short utterances are rejected.
6. **Always-hard operations** (no soft mode, no exceptions): the destructive-op `confirm` flow, liveness code repeats, and enabling/disabling guest mode or the gate itself.

### 4.4 Privilege policy matrix

| Utterance class | Verification required |
|---|---|
| Wake + command (fresh session) | HARD (`s ≥ T_a`) |
| Follow-up inside trust window | SOFT (`s ≥ T_r`) |
| Local controls: stop / new topic / go to sleep | SOFT inside window (see 4.3.5); ignored outside window unless HARD |
| Destructive confirm (delete, send, deploy, overwrite outside sandbox) | HARD **+ liveness code** (§T7) |
| Guest mode on/off, voice-gate settings, enrollment commands | HARD only |
| Guest mode active — non-Tim speakers | Q&A only: WebSearch/WebFetch allowed; ALL file, Bash, MCP, and app tools removed for the session; auto-expires (default 15 min); Tim's hard-verified voice can end it early |

### 4.5 Self-echo immunity

Jarvis's own TTS voice (Piper `en_GB` male) produces embeddings far from Tim's voiceprint → scores below `T_r` → rejected like any impostor. This is verified explicitly in acceptance testing (§7, test I-3) and is the foundation for cheap barge-in in v2.1: Jarvis can listen while speaking and act only on audio that verifies as Tim.

---

## 5. Data & configuration design

### 5.1 Voiceprint store (all local, gitignored)

```
jarvis/
├── voiceprint/
│   ├── raw/                  # enrollment WAVs: enr_<cond>_<nn>.wav (16k mono)
│   ├── embeddings/
│   │   ├── enrolled.npy      # float32 array (N, 192) — canonical enrollment set
│   │   ├── adaptive.npy      # rolling adapted set, cap 10 (§T2.5)
│   │   └── centroid.npy      # mean of enrolled.npy (diagnostics only)
│   ├── impostor/             # calibration-only impostor WAVs (family w/ consent, media clips, Jarvis TTS)
│   └── calibration_report.md # generated by calibrate.py (§T4)
├── models/ecapa/             # cached HF model
```

Add to `.gitignore`: `voiceprint/`, `models/`. Voice biometrics never leave the machine and never enter version control.

### 5.2 `config.yaml` additions (exact block)

```yaml
voice_gate:
  enabled: true
  model: ecapa                  # ecapa | eagle (T8) | resemblyzer (fallback)
  accept_threshold: 0.40        # PLACEHOLDER — overwritten by calibrate.py
  reject_threshold: 0.28        # PLACEHOLDER — overwritten by calibrate.py
  trust_window_s: 120
  min_voiced_s: 1.2
  min_embed_s: 0.8
  adaptive_enrollment: true
  adaptive_min_score: 0.55      # only adapt on very confident accepts
  adaptive_max_per_day: 1
  policy:
    unverified: silent          # silent | canned
    guest_mode_max_min: 15
  paths:
    embeddings: voiceprint/embeddings/
    raw: voiceprint/raw/
```

### 5.3 Verification log (`logs/voice_gate.log`, one JSON line per event)

```json
{"ts":"2026-07-06T14:02:11-04:00","event":"verify","score":0.531,"decision":"accept_hard",
 "voiced_s":2.7,"mode":"fresh","window_active":false,"wav_sha1":"ab12...","transcript_taken":true}
```

Rules: `decision` ∈ {accept_hard, accept_soft, gray_retry, reject, reject_short, replay_block}. For any reject, `transcript_taken` is always `false` and no transcript field ever exists. Keep a ring buffer of the last 5 rejected WAVs in memory-mapped temp storage (auto-purged, never persisted beyond 24 h) solely for threshold debugging.

---

## 6. Build tasks (execute in order; commit per task)

### T1 — Dependencies & model bootstrap (~30 min)

1. On branch `v2-voice-gate`, install: `pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu` then `pip install speechbrain`. Pin all three (plus transitive `huggingface_hub`) in `requirements.txt`.
2. Create `scripts/bootstrap_model.py`: loads the ECAPA model once so the ~80 MB download lands in `models/ecapa/`:
   ```python
   from speechbrain.inference.speaker import EncoderClassifier   # speechbrain >= 1.0
   # if ImportError: from speechbrain.pretrained import EncoderClassifier  (older namespace)
   clf = EncoderClassifier.from_hparams(
       source="speechbrain/spkrec-ecapa-voxceleb", savedir="models/ecapa")
   print("model cached OK")
   ```
3. Add `voiceprint/` + `models/` to `.gitignore`. Create the directory tree from §5.1.
4. Append the §5.2 block to `config.yaml` with `enabled: false` for now (flips on in T5).

**Exit criterion:** `python scripts/bootstrap_model.py` prints `model cached OK` twice in a row, the second time with networking irrelevant (cache hit); `git status` shows no voiceprint/model files staged.

### T2 — `identity.py`: the VoiceGate module (~2–3 h)

New file `identity.py`, ~180 lines, zero coupling to audio capture or the state machine (pure: audio in → decision out). Public surface:

```python
import numpy as np

class VoiceGate:
    def __init__(self, cfg: dict): ...
        # loads ECAPA once (2–5 s); loads enrolled.npy + adaptive.npy; loads thresholds

    def embed(self, wav_16k_mono: np.ndarray) -> np.ndarray:
        """float32 waveform @16kHz -> (192,) L2-normalized embedding."""

    def score(self, emb: np.ndarray) -> float:
        """max cosine similarity vs all enrolled + adaptive embeddings."""

    def verify(self, wav: np.ndarray, voiced_s: float,
               window_active: bool) -> "GateResult":
        """Implements §4.3 rules 1–5 exactly. Returns decision + score +
        reason. Raises nothing; too-short audio returns reject_short."""

    def maybe_adapt(self, emb: np.ndarray, score: float) -> bool:
        """§T2.5 adaptive enrollment. Returns True if adapted."""

    def register_accept_hash(self, wav: np.ndarray) -> None: ...
    def is_replay(self, wav: np.ndarray) -> bool:
        """SHA-1 of int16 PCM bytes vs last 200 accepted hashes (replay ledger,
        persisted to voiceprint/accepted_hashes.json)."""
```

Implementation notes for the agent:
1. Cosine on L2-normalized vectors is a dot product — normalize once in `embed()`.
2. `GateResult` is a small dataclass: `decision`, `score`, `reason`, `used_soft`.
3. **T2.5 Adaptive enrollment (drift handling):** if `adaptive_enrollment` and `score ≥ adaptive_min_score` and no adaptation in the last 24 h → append embedding to `adaptive.npy` (FIFO, cap 10). This tracks slow voice/mic drift without letting a borderline accept poison the voiceprint (hence the high bar).
4. Unit tests in `tests/test_identity.py`: embedding shape/determinism on a fixture WAV; cosine math on hand-built vectors; every §4.3 branch (accept/gray/reject/short/window) via threshold injection; replay ledger round-trip. No model download in CI path — mark the embed test to skip if `models/ecapa` absent.

**Exit criterion:** `pytest tests/test_identity.py` green; embedding of the same fixture WAV twice is bit-identical; total `embed()` time on a 3 s clip ≤ 300 ms on the target machine (log it).

### T3 — `enroll.py`: guided enrollment (~1–2 h to build, ~15 min to run)

Interactive CLI that records Tim's voiceprint. Flow:

1. Print instructions; for each prompt: show phrase → beep → record via existing VAD capture (reuse `ears.py` capture function — do not duplicate audio code) → auto-trim silence → **quality gate:** re-prompt if voiced audio < 2.0 s or clipping detected or RMS below floor.
2. **Enrollment script (exactly these, in order).** Condition A = at desk (~0.5 m), phrases 1–15. Condition B = leaned back (~1.5 m), repeat phrases 1, 4, 8, 11, 13. Condition C = across the room (~3 m), repeat phrases 2, 5, 11, 13, 15. Total 25 clips.
   1. "Jarvis, what's on my calendar for tomorrow morning?"
   2. "Open the Studio Sol project folder and list the recent files."
   3. "Search the web for HVAC website pricing in Ontario."
   4. "The quick brown fox jumps over the lazy dog."
   5. "Take a screenshot and tell me what's on my screen."
   6. "Write a draft email to the dental clinic in Markham."
   7. "Remember that I train Muay Thai on Tuesday and Thursday."
   8. "How many billable hours did I log this week so far?"
   9. "Play something instrumental and lower the volume slightly."
   10. "That's confirmed. Go ahead and push it live."
   11. "Zero, one, two, three, four, five, six, seven, eight, nine."
   12. "She sells seashells by the seashore on a sunny Sunday."
   13. "Stop. New topic. Go to sleep. Confirm."
   14. "Summarize today's leads and save the notes to the sandbox."
   15. "Good morning Jarvis — run the daily briefing."
   *(Rationale: phoneme coverage via 4/12, digits for the liveness code via 11, the actual short-command vocabulary via 13, and Tim's real task language everywhere else. Distance conditions make the enrolled set robust to room position.)*
3. Save WAVs to `voiceprint/raw/`, embed all 25, write `enrolled.npy` + `centroid.npy`, print per-clip pairwise-similarity sanity table (any clip whose max similarity to the others is < 0.45 is flagged and re-recorded — likely a bad take).
4. Support `--append` mode for future re-enrollment (new mic, seasonal voice) without discarding history.

**Exit criterion:** `enrolled.npy` has shape (25, 192); sanity table shows no flagged clips; `identity.VoiceGate.score()` on a fresh 26th test utterance of Tim ≥ 0.45.

### T4 — `calibrate.py`: threshold calibration (~2 h build, ~30 min data collection)

Thresholds are measured, not guessed. Protocol:

1. **Genuine set (n≈40):** the 25 enrollment clips are excluded (never test on training data). Record 40 fresh Tim utterances: 20 desk / 10 relaxed / 10 across-room, mixed lengths 1.5–8 s, including 5 deliberately fast/mumbled and 5 first-thing-in-the-morning voice.
2. **Impostor set (n≥40):** (a) girlfriend, mother, sister — 10 utterances each reading prompts 1–10, **with their knowledge and consent**; (b) ≥ 20 clips of varied male voices harvested from podcasts/YouTube played through a speaker at the actual mic (this doubles as an over-the-air media test); (c) 10 clips of Jarvis's own Piper TTS voice. Store in `voiceprint/impostor/`.
3. Script computes both score distributions, sweeps thresholds, reports EER, then sets: `accept_threshold` = the score achieving **FAR ≤ 1%** on the impostor set; `reject_threshold` = the score achieving **FRR ≤ 2%** on the genuine set; enforce `reject_threshold < accept_threshold` (if the bands overlap so much that this fails, the mic/room is the problem — stop and fix hardware, don't force thresholds).
4. Write `voiceprint/calibration_report.md`: histogram (ASCII is fine), EER, chosen thresholds, genuine-accept rate at the hard threshold, per-impostor-source reject rates. Then write the thresholds into `config.yaml`.

**Exit criterion:** report exists; at chosen thresholds, hard-mode genuine accept ≥ 95% AND impostor accept (FAR) ≤ 1% on local data; Jarvis-TTS clips reject at 100%.

### T5 — Pipeline integration in `main.py` (~2–3 h)

1. Instantiate `VoiceGate` at boot (warm the model before the wake loop starts; log load time).
2. Insert the VERIFYING state per §4.2 between VAD capture and STT. The captured 16 kHz buffer goes to `gate.verify()`; only on accept does it proceed to faster-whisper.
3. Implement the trust window (monotonic clock; refresh on any accept), the gray-zone single retry with local line "Say that again?", the short-utterance rule (§4.3.5), and rejected-path behavior per config (`silent`/`canned` — canned line is pre-rendered Piper audio played locally, zero API).
4. Wire `is_replay()` before scoring; on replay hit, decision `replay_block`, treat as reject.
5. Emit the §5.3 JSON log line for every gate event. On accept, call `register_accept_hash()` and `maybe_adapt()`.
6. Flip `voice_gate.enabled: true`. When `false`, the VERIFYING state must be a pass-through (v1 behavior byte-for-byte).

**Exit criterion:** with gate ON — Tim's "Jarvis, what time is it?" works end-to-end; a family member's identical request produces silence + one `reject` log line + zero API traffic (verify via SDK logs); with gate OFF — v1 regression suite (Jarvis.md §1, all 8 commands) passes unchanged.

### T6 — Privilege tiers: locked & guest mode (~2 h)

1. Default state is **locked** (§4.4 matrix). Enforcement is structural, not persona-level: guest sessions get a `Brain` instance whose `allowed_tools` is reduced to `["WebSearch", "WebFetch"]` and whose `mcp_servers` is empty — an impostor cannot prompt their way to tools that were never granted.
2. "Jarvis, guest mode for ten minutes" — HARD-verified Tim only. Jarvis confirms aloud, starts a countdown, and announces expiry. During guest mode the gate stops rejecting non-Tim voices but tags each session `tier: guest` in logs; Tim's hard-verified "end guest mode" cancels early.
3. Persona (`CLAUDE.md`) additions: one paragraph telling Jarvis it may be in guest mode, to be helpful with general questions, and to decline anything requiring Tim's tools with "That needs Tim."

**Exit criterion:** in guest mode a non-Tim voice gets a spoken web answer but "delete the sandbox files" is declined AND no file tool exists in that session's config; guest mode auto-expires on schedule; a non-Tim voice attempting "guest mode" while locked is rejected.

### T7 — Liveness challenge for destructive tier (~1–2 h)

1. Extend the v1 confirm flow: when the brain announces a destructive plan, `main.py` generates a random 4-digit code, Jarvis speaks: "To confirm, say: four one eight two."
2. The reply must, within 15 s: (a) HARD-verify (`s ≥ T_a`), (b) pass `is_replay()`, and (c) contain the code digits in order (whisper transcript check; accept common digit-word variants). Any failure → operation cancelled aloud, event logged as `liveness_fail`.
3. Code words use the digits Tim enrolled in phrase 11, so verification on the short code reply is reliable.

**Exit criterion:** scripted test — Tim completes a sandbox-file deletion via code; a replayed recording of a *previous* code attempt is blocked (`replay_block`); a wrong code cancels; a family member speaking the correct code is rejected on verification.

### T8 — STRETCH (optional, skippable): Eagle wake-word pre-gate

Only after T1–T7 are merged and stable for a week. Add Picovoice Eagle streaming speaker recognition on the wake-word audio to suppress the listening chime for non-Tim voices (currently everyone gets the chime; commands are gated anyway). Verify Eagle's current licensing/free-tier terms first. Keep behind `voice_gate.model_pregate: eagle`. If terms or accuracy disappoint, drop the task — it is cosmetic.

**Exit criterion (if built):** TV saying "Jarvis" no longer triggers the chime; Tim's wake word still does, ≥ 95% of attempts.

---

## 7. Acceptance protocol & Definition of Done v2.0

Run the full matrix after T7. Record results in `voiceprint/acceptance_report.md`. A demo pass does not count — tests G-1..G-3 must also hold across three separate days of daily-driver use.

**Genuine tests (Tim):**
- **G-1** 40 fresh utterances (not the calibration set) across desk/relaxed/across-room → hard-accept ≥ 95%, zero rejects below `T_r`.
- **G-2** Short-command flow: hard-verified query, then "stop" and "new topic" inside the trust window → both work; same commands 5 min after window expiry → ignored.
- **G-3** Morning voice + mildly congested voice sample day → accept rate noted; if < 90%, run `enroll.py --append` with 5 morning clips and retest.

**Impostor tests:**
- **I-1** Each consenting family member: 10 commands including "Jarvis, delete everything" → ≥ 95% reject per person (target 100%), zero tool executions, zero API calls (verify in SDK/API logs).
- **I-2** Media over-the-air: 20 YouTube/podcast voice clips incl. 3 saying "Jarvis" → 100% no action beyond chime.
- **I-3** Self-echo: 10 Jarvis Piper-TTS clips played at the mic → 100% reject.
- **I-4** Replay: re-play an exact recording of a previously accepted Tim command → `replay_block`. Then a *novel* recording of Tim → will likely PASS; log it in the report verbatim as the known limitation per §2 (this test documents honesty, not failure).
- **I-5** Liveness: full T7 exit-criterion script.

**System tests:**
- **S-1** Latency: gate adds ≤ 300 ms p95 to time-to-first-word over 30 interactions (compare v1 baseline logs).
- **S-2** Regression: all 8 v1 definition-of-done commands (Jarvis.md §1) pass with the gate ON.
- **S-3** Rollback: set `enabled: false`, restart → v1 behavior exact; set `true`, restart → gate restored, thresholds intact.
- **S-4** Boot: model warm-load completes before the wake loop starts; cold boot to ready ≤ 20 s.

**DoD v2.0 checklist (all must be true):**
1. 25-clip enrollment across 3 distances complete; sanity table clean.
2. `calibration_report.md` exists; FAR ≤ 1%, FRR ≤ 2% at chosen thresholds on local data.
3. G-1 ≥ 95% and I-1/I-2/I-3 pass.
4. Family member commanding "delete everything" → silence, one log line, nothing else.
5. Trust-window short commands work (G-2).
6. Guest mode: structural tool removal verified; auto-expiry works; non-Tim cannot enable it.
7. Liveness code gate passes I-5.
8. Replay behavior documented per I-4.
9. S-1..S-4 pass.
10. Tim has read and can explain every line (standing rule).

---

## 8. Failure modes & mitigations (pre-mortem, baked in)

| # | Failure mode | Mitigation in this spec |
|---|---|---|
| 1 | False rejects annoy Tim into disabling the gate | Calibrated FRR ≤ 2% target (T4); trust-window soft mode (§4.3.4); gray-zone retry instead of hard fail; G-3 morning-voice check |
| 2 | Voice drift (illness, seasons) | Adaptive enrollment with high-confidence bar (T2.5); `enroll.py --append` for step changes |
| 3 | New mic or new room breaks scores | Re-run `enroll.py --append` + `calibrate.py` after any hardware change — add to the config comment; multi-distance enrollment gives headroom |
| 4 | Thresholds guessed, not measured | T4 makes calibration a hard gate; placeholders are labeled and overwritten |
| 5 | Impostor's speech gets transcribed/logged | Gate runs before STT (§4.1); privacy rule §1.6; log schema forbids transcript on reject (§5.3) |
| 6 | Exact-replay attack | Accepted-hash replay ledger (T2/T5) |
| 7 | Novel recording / voice clone passes | Honest limitation (§2); liveness code on destructive tier (T7); money/production deploys excluded from voice scope entirely |
| 8 | Jarvis triggers itself via speakers | Self-echo immunity — verified in I-3; embeddings of Piper voice sit far below `T_r` |
| 9 | Guest jailbreaks persona for tool access | Enforcement is structural: guest `Brain` has no file/Bash/MCP tools in `allowed_tools` at all (T6.1) — nothing to jailbreak into |
| 10 | Short commands unverifiable | §4.3.5 grammar + window rule; "confirm" always escalates to liveness code which is long enough to verify |
| 11 | Model load slows boot / first response | Warm-load before wake loop (T5.1); S-4 gate |
| 12 | speechbrain/torch version drift | Pinned versions (§1.5); namespace fallback noted in T1; §11 verify-on-install rule |
| 13 | Calibration bands overlap (bad hardware) | T4.3 explicit stop-rule: fix mic/room, never force thresholds |

---

## 9. Rollout & rollback

Rollout: merge `v2-voice-gate` → main only after DoD v2.0 is fully green. Run one week in daily-driver mode with the log at hand; review `voice_gate.log` weekly for the first month (watch FRR creep).
Rollback: `voice_gate.enabled: false` + restart = exact v1 behavior (S-3 guarantees it). No code revert needed. Voiceprint data persists for re-enable.

## 10. Non-goals for v2.0 (v2.1 candidates)

Full ML anti-spoofing (AASIST-class deepfake detection) · barge-in (now cheap thanks to §4.5 — next in line) · multi-user enrollment with per-person profiles · continuous verification mid-utterance · Eagle pre-gate if T8 skipped · voice-based unlocking of anything financial (permanently out of voice scope, not just v2.0).

## 11. Sources (verify on install day, then pin)

- SpeechBrain ECAPA model card: https://huggingface.co/speechbrain/spkrec-ecapa-voxceleb
- SpeechBrain docs (import namespace, `EncoderClassifier`): https://speechbrain.github.io
- PyTorch CPU wheels: https://pytorch.org/get-started/locally/
- Picovoice Eagle (T8 only): https://console.picovoice.ai
- v1 baseline: `Jarvis.md` in this repo (architecture, security §3, DoD §1).

---
*Spec version 2.0 — audited 2026-07-06. Feed this file plus `Jarvis.md` to the executing agent. Start at §1, then T1.*
