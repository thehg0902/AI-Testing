"""identity.py — the VoiceGate: speaker verification for Jarvis (spec §4.3, T2).

Pure module: audio in -> decision out. Zero coupling to audio capture or the
state machine. The ECAPA model is loaded once on first use (or warm()); all
decision logic works without it, so unit tests run model-free (spec T2.4).

Decision rules implemented here are spec §4.3 EXACTLY:
  1. s >= T_a                      -> accept_hard
  2. T_r <= s < T_a (no window)    -> gray_retry   (caller retries ONCE)
  3. s <  T_r                      -> reject
  4. window active, s >= T_r       -> accept_soft
  5. short utterances              -> reject_short (reason tells the caller
     whether the §4.3.5 grammar-only path is allowed)
"""

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

EMB_DIM = 192           # ECAPA-TDNN embedding size
REPLAY_LEDGER_CAP = 200  # last N accepted hashes (spec T2)
ADAPTIVE_CAP = 10        # rolling adapted embeddings (spec T2.5)


@dataclass
class GateResult:
    decision: str    # accept_hard | accept_soft | gray_retry | reject | reject_short | replay_block
    score: float     # max cosine similarity (nan when not embeddable)
    reason: str
    used_soft: bool = False

    @property
    def accepted(self) -> bool:
        return self.decision in ("accept_hard", "accept_soft")


class VoiceGate:
    def __init__(self, cfg: dict, load_model: bool = True):
        vg = cfg["voice_gate"]
        self.t_accept = float(vg["accept_threshold"])
        self.t_reject = float(vg["reject_threshold"])
        self.min_voiced_s = float(vg["min_voiced_s"])
        self.min_embed_s = float(vg["min_embed_s"])
        self.adaptive_on = bool(vg["adaptive_enrollment"])
        self.adaptive_min_score = float(vg["adaptive_min_score"])

        root = Path(cfg.get("root", "."))
        emb_dir = root / vg["paths"]["embeddings"]
        emb_dir.mkdir(parents=True, exist_ok=True)
        self._enrolled_path = emb_dir / "enrolled.npy"
        self._adaptive_path = emb_dir / "adaptive.npy"
        self._adaptive_meta_path = emb_dir / "adaptive_meta.json"
        self._ledger_path = root / "voiceprint" / "accepted_hashes.json"

        self.enrolled = self._load_npy(self._enrolled_path)   # (N, 192) or empty
        self.adaptive = self._load_npy(self._adaptive_path)   # (M<=10, 192) or empty
        self._ledger = self._load_ledger()
        self._model = None
        self._model_dir = root / "models" / "ecapa"
        if load_model:
            self.warm()

    # ── model ────────────────────────────────────────────────────────────

    def warm(self) -> float:
        """Load ECAPA now (boot-time warm-up, spec T5.1). Returns load seconds."""
        if self._model is not None:
            return 0.0
        t0 = time.monotonic()
        try:
            from speechbrain.inference.speaker import EncoderClassifier  # >= 1.0
        except ImportError:  # older namespace (spec T1 fallback)
            from speechbrain.pretrained import EncoderClassifier
        self._model = EncoderClassifier.from_hparams(
            source="speechbrain/spkrec-ecapa-voxceleb",
            savedir=str(self._model_dir),
            run_opts={"device": "cpu"},
        )
        return time.monotonic() - t0

    def embed(self, wav_16k_mono: np.ndarray) -> np.ndarray:
        """float32 waveform @16 kHz -> (192,) L2-normalized embedding."""
        import torch

        if self._model is None:
            self.warm()
        wav = torch.from_numpy(np.ascontiguousarray(wav_16k_mono, dtype=np.float32))
        with torch.no_grad():
            emb = self._model.encode_batch(wav.unsqueeze(0)).squeeze().cpu().numpy()
        emb = emb.astype(np.float32)
        # L2-normalize once here so cosine similarity is a plain dot product.
        return emb / (np.linalg.norm(emb) + 1e-10)

    # ── scoring & decision (spec §4.3) ───────────────────────────────────

    def score(self, emb: np.ndarray) -> float:
        """Max cosine similarity vs all enrolled + adaptive embeddings."""
        refs = self._all_refs()
        if refs.size == 0:
            raise RuntimeError("no enrolled voiceprint — run enroll.py first")
        return float(np.max(refs @ emb))  # rows are L2-normalized -> dot = cosine

    def centroid_score(self, emb: np.ndarray) -> float:
        """Similarity vs enrollment centroid — diagnostics only (spec §3)."""
        refs = self._all_refs()
        c = refs.mean(axis=0)
        c /= np.linalg.norm(c) + 1e-10
        return float(c @ emb)

    def verify(self, wav: np.ndarray, voiced_s: float, window_active: bool) -> GateResult:
        """Spec §4.3 rules 1–5. Never raises; too-short audio -> reject_short."""
        # Rule 5 — short utterances.
        if voiced_s < self.min_voiced_s:
            if window_active and voiced_s >= self.min_embed_s:
                s = self.score(self.embed(wav))  # embeddable short: soft check
                if s >= self.t_reject:
                    return GateResult("accept_soft", s, "short_soft_window", used_soft=True)
                return GateResult("reject", s, "short_below_reject")
            if window_active:
                # Too short to embed. The §4.3.5 grammar-only path is the
                # CALLER's call (needs local STT); we signal it's permitted.
                return GateResult("reject_short", float("nan"), "grammar_window_allowed")
            return GateResult("reject_short", float("nan"), "short_outside_window")

        s = self.score(self.embed(wav))
        if s >= self.t_accept:                       # rule 1
            return GateResult("accept_hard", s, "hard")
        if window_active and s >= self.t_reject:     # rule 4
            return GateResult("accept_soft", s, "trust_window", used_soft=True)
        if s >= self.t_reject:                       # rule 2 — caller retries once
            return GateResult("gray_retry", s, "gray_zone")
        return GateResult("reject", s, "below_reject")  # rule 3

    # ── adaptive enrollment (spec T2.5) ──────────────────────────────────

    def maybe_adapt(self, emb: np.ndarray, score: float, now: float | None = None) -> bool:
        """Append to adaptive set on very confident accepts, max once per 24 h."""
        if not self.adaptive_on or score < self.adaptive_min_score:
            return False
        now = time.time() if now is None else now
        meta = {"last_adapt_ts": 0.0}
        if self._adaptive_meta_path.exists():
            meta = json.loads(self._adaptive_meta_path.read_text())
        if now - float(meta.get("last_adapt_ts", 0.0)) < 24 * 3600:
            return False
        rows = [emb] if self.adaptive.size == 0 else list(self.adaptive) + [emb]
        self.adaptive = np.stack(rows[-ADAPTIVE_CAP:]).astype(np.float32)  # FIFO cap
        np.save(self._adaptive_path, self.adaptive)
        self._adaptive_meta_path.write_text(json.dumps({"last_adapt_ts": now}))
        return True

    # ── replay ledger (spec T2 / §8.6) ───────────────────────────────────

    @staticmethod
    def _wav_sha1(wav: np.ndarray) -> str:
        pcm16 = (np.clip(wav, -1.0, 1.0) * 32767.0).astype(np.int16)
        return hashlib.sha1(pcm16.tobytes()).hexdigest()

    def is_replay(self, wav: np.ndarray) -> bool:
        return self._wav_sha1(wav) in self._ledger

    def register_accept_hash(self, wav: np.ndarray) -> None:
        h = self._wav_sha1(wav)
        if h in self._ledger:
            return
        self._ledger.append(h)
        self._ledger = self._ledger[-REPLAY_LEDGER_CAP:]
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self._ledger_path.write_text(json.dumps(self._ledger))

    # ── internals ────────────────────────────────────────────────────────

    def _all_refs(self) -> np.ndarray:
        if self.enrolled.size == 0:
            return self.adaptive
        if self.adaptive.size == 0:
            return self.enrolled
        return np.vstack([self.enrolled, self.adaptive])

    @staticmethod
    def _load_npy(path: Path) -> np.ndarray:
        if path.exists():
            return np.load(path).astype(np.float32)
        return np.empty((0, EMB_DIM), dtype=np.float32)

    def _load_ledger(self) -> list:
        if self._ledger_path.exists():
            return json.loads(self._ledger_path.read_text())
        return []
