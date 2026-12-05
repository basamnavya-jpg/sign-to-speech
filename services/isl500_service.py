"""
isl500_service.py
=================
Backend service that integrates the ISL500 trained GRU model into the
Sign-to-Speech web application.

Responsibilities
----------------
1. Load the GRUClassifier checkpoint (best_model.pt) exactly once at startup.
2. Accept raw MediaPipe hand landmark arrays (frames, 2, 21, 3) from the
   WebSocket recognition endpoint.
3. Apply the EXACT same preprocessing pipeline used during training:
       remove_empty_frames  →  normalize_landmarks  →
       flatten_frames       →  pad_or_truncate  →  GRU inference
4. Return the predicted ISL sign label, confidence, and top-K candidates.
5. Provide temporal smoothing via a majority-vote over the last N predictions,
   which reduces display jitter without touching the model weights.

The model is loaded only once and shared across all WebSocket connections.
"""

import logging
import sys
from collections import Counter, deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import numpy as np

logger = logging.getLogger("ISL500Service")

# ── Path bootstrap (allow this module to import from ../src) ──────────────────
_THIS_DIR = Path(__file__).resolve().parent          # services/
_PROJ_DIR = _THIS_DIR.parent                         # project root (sign-to-speech/)
_SRC_DIR  = _PROJ_DIR / "src"                        # project root/src

# Insert src/ and project root into sys.path so the copied modules resolve
for _p in [str(_SRC_DIR), str(_PROJ_DIR)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ── Lazy imports (guarded so the module can be imported for type checking) ─────
_torch = None
_GRUClassifier = None
_preprocess_sample = None
_pad_or_truncate = None
_compute_seq_lengths = None


def _ensure_imports():
    """Import heavy ML dependencies the first time they are needed."""
    global _torch, _GRUClassifier, _preprocess_sample, _pad_or_truncate, _compute_seq_lengths
    if _torch is not None:
        return  # already imported

    import torch as _t
    _torch = _t

    # Preprocessing (copied from sign-lan/src/preprocessing.py)
    from src.isl_preprocessing import preprocess_sample, pad_or_truncate  # type: ignore
    _preprocess_sample = preprocess_sample
    _pad_or_truncate = pad_or_truncate

    # Feature extraction helper (compute_seq_lengths)
    from src.isl_feature_extraction import compute_seq_lengths  # type: ignore
    _compute_seq_lengths = compute_seq_lengths

    # GRUClassifier architecture (must match training exactly)
    from src.isl_train import GRUClassifier, get_device  # type: ignore
    _GRUClassifier = GRUClassifier


# ── Constants shared with the copied config ───────────────────────────────────
# We read these directly so this module stays self-contained even if config.py paths differ.
MAX_SEQ_LEN: int  = 150
FEATURE_DIM: int  = 126     # 2 hands * 21 landmarks * 3 coords
EXPECTED_PER_FRAME_SHAPE = (2, 21, 3)   # shape after the frame axis

# Checkpoint location
# Checkpoint now lives inside this project: models/checkpoints/best_model.pt
# No dependency on the external sign-lan directory.
_DEFAULT_CKPT = _PROJ_DIR / "models" / "checkpoints" / "best_model.pt"


# ── Temporal smoother ─────────────────────────────────────────────────────────

class TemporalSmoother:
    """
    Majority-vote smoother over the last `window` predictions.

    Returns the prediction only when it has appeared at least `min_votes`
    times in the sliding window, reducing single-frame noise.
    """

    def __init__(self, window: int = 10, min_votes: int = 4):
        self.window = window
        self.min_votes = min_votes
        self._history: deque = deque(maxlen=window)

    def push(self, label: str, confidence: float) -> Optional[Dict[str, Any]]:
        """
        Add a new prediction.  Returns the stable prediction if it passes
        the majority-vote threshold, otherwise returns None.

        Args:
            label:      predicted label from the model.
            confidence: predicted confidence (0.0 – 1.0).

        Returns:
            dict {"label", "confidence"} or None when prediction is unstable.
        """
        self._history.append((label, confidence))

        counts = Counter(lbl for lbl, _ in self._history)
        most_common_label, votes = counts.most_common(1)[0]

        if votes >= self.min_votes and most_common_label not in ("", "none"):
            # Average confidence across matching entries
            matching_confs = [c for lbl, c in self._history if lbl == most_common_label]
            avg_conf = float(sum(matching_confs) / len(matching_confs))
            return {"label": most_common_label, "confidence": avg_conf}

        return None

    def reset(self):
        self._history.clear()


# ── Main service class ────────────────────────────────────────────────────────

class ISL500Service:
    """
    Singleton service wrapping the trained ISL500 GRU classifier.

    Load once at startup via `load()`.  Call `predict()` for each frame batch.
    """

    def __init__(self):
        self._model = None
        self._device = None
        self._label_to_id: Dict[str, int] = {}
        self._id_to_label: Dict[int, str] = {}
        self._num_classes: int = 0
        self._checkpoint_path: Optional[Path] = None
        self._loaded: bool = False
        self._load_error: Optional[str] = None

    # ── Startup ───────────────────────────────────────────────────────────────

    def load(self, checkpoint_path: Optional[Union[str, Path]] = None) -> bool:
        """
        Load the GRUClassifier checkpoint.  Should be called once at startup.

        Args:
            checkpoint_path: explicit path to best_model.pt.
                             Defaults to ../sign-lan/models/checkpoints/best_model.pt
                             relative to the project root.

        Returns:
            True on success, False on failure (details in self.load_error).
        """
        _ensure_imports()

        try:
            ckpt_path = Path(checkpoint_path) if checkpoint_path else _DEFAULT_CKPT
            if not ckpt_path.exists():
                raise FileNotFoundError(f"Checkpoint not found: {ckpt_path}")

            self._checkpoint_path = ckpt_path
            logger.info(f"Loading ISL500 checkpoint from: {ckpt_path}")

            # Determine device
            from src.isl_train import get_device  # type: ignore
            self._device = get_device()

            # Load checkpoint
            ckpt = _torch.load(str(ckpt_path), map_location=self._device, weights_only=False)
            self._label_to_id = ckpt["label_to_id"]
            self._id_to_label = {int(v): k for k, v in self._label_to_id.items()}
            self._num_classes = len(self._label_to_id)

            cfg: Dict[str, Any] = ckpt.get("config", {})
            hidden_size = cfg.get("gru_hidden", 256)
            num_layers  = cfg.get("gru_layers", 2)
            fc_hidden   = cfg.get("fc_hidden", 256)
            dropout     = cfg.get("gru_dropout", 0.3)
            input_size  = cfg.get("feature_dim", FEATURE_DIM)

            self._model = _GRUClassifier(
                input_size=input_size,
                hidden_size=hidden_size,
                num_layers=num_layers,
                num_classes=self._num_classes,
                dropout=dropout,
                fc_hidden=fc_hidden,
            ).to(self._device)
            self._model.load_state_dict(ckpt["model_state_dict"])
            self._model.eval()

            self._loaded = True
            self._load_error = None
            logger.info(
                f"ISL500 model loaded: {self._num_classes} classes, "
                f"device={self._device}, "
                f"epoch={ckpt.get('epoch', '?')}"
            )
            return True

        except Exception as exc:
            self._loaded = False
            self._load_error = str(exc)
            logger.error(f"Failed to load ISL500 model: {exc}", exc_info=True)
            return False

    # ── Status ────────────────────────────────────────────────────────────────

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def load_error(self) -> Optional[str]:
        return self._load_error

    def status(self) -> Dict[str, Any]:
        """Return a JSON-safe status dictionary."""
        return {
            "loaded": self._loaded,
            "num_classes": self._num_classes,
            "device": str(self._device) if self._device else None,
            "checkpoint": self._checkpoint_path.name if self._checkpoint_path else None,
            "error": self._load_error,
        }

    # ── Inference ─────────────────────────────────────────────────────────────

    def predict(
        self,
        raw_landmarks: np.ndarray,
        top_k: int = 5,
    ) -> Dict[str, Any]:
        """
        Classify a MediaPipe landmark sequence using the loaded ISL500 model.

        Args:
            raw_landmarks: numpy array of shape (frames, 2, 21, 3) OR (frames, 126).
            top_k:         number of top predictions to return (default 5).

        Returns:
            dict with keys:
                label            - top-1 predicted sign name
                confidence       - top-1 probability [0.0, 1.0]
                class_id         - top-1 integer class ID
                top_k            - list of {label, confidence, class_id}
                raw_frame_count  - input frames
                effective_seq_len- non-padded frames after preprocessing

        Raises:
            RuntimeError: if the model is not loaded.
            ValueError:   if the input array has wrong shape or non-finite values.
        """
        if not self._loaded or self._model is None:
            raise RuntimeError("ISL500 model is not loaded. Call load() first.")

        # ── Validate & preprocess ──────────────────────────────────────────────
        if not isinstance(raw_landmarks, np.ndarray):
            raw_landmarks = np.asarray(raw_landmarks, dtype=np.float32)
        raw_landmarks = raw_landmarks.astype(np.float32)

        if not np.all(np.isfinite(raw_landmarks)):
            raise ValueError("Input contains NaN or Inf values.")

        raw_frame_count = raw_landmarks.shape[0]

        if raw_landmarks.ndim == 4:
            if raw_landmarks.shape[1:] != EXPECTED_PER_FRAME_SHAPE:
                raise ValueError(
                    f"Expected per-frame shape (2, 21, 3), got {raw_landmarks.shape[1:]}."
                )
            processed = _preprocess_sample(raw_landmarks, max_seq_len=MAX_SEQ_LEN)
        elif raw_landmarks.ndim == 2:
            if raw_landmarks.shape[1] != FEATURE_DIM:
                raise ValueError(
                    f"Expected feature dim {FEATURE_DIM}, got {raw_landmarks.shape[1]}."
                )
            processed = _pad_or_truncate(raw_landmarks, max_seq_len=MAX_SEQ_LEN)
        else:
            raise ValueError(
                f"Invalid shape {raw_landmarks.shape}. Expected (F, 2, 21, 3) or (F, 126)."
            )

        # ── Inference ──────────────────────────────────────────────────────────
        tensor_x = _torch.from_numpy(processed).unsqueeze(0).to(self._device)
        lengths = _compute_seq_lengths(tensor_x)

        with _torch.inference_mode():
            logits = self._model(tensor_x, lengths)
            probs  = _torch.softmax(logits, dim=-1)

        k = max(1, min(top_k, self._num_classes))
        top_probs, top_indices = probs.topk(k, dim=-1)

        top_probs_list   = top_probs[0].cpu().tolist()
        top_indices_list = top_indices[0].cpu().tolist()

        top_k_list = [
            {
                "label": self._id_to_label[idx],
                "confidence": float(prob),
                "class_id": int(idx),
            }
            for prob, idx in zip(top_probs_list, top_indices_list)
        ]

        return {
            "label": top_k_list[0]["label"],
            "confidence": float(top_k_list[0]["confidence"]),
            "class_id": int(top_k_list[0]["class_id"]),
            "top_k": top_k_list,
            "raw_frame_count": int(raw_frame_count),
            "effective_seq_len": int(lengths[0].item()),
        }

    # ── MediaPipe landmark extraction helper (server-side) ────────────────────

    @staticmethod
    def extract_landmarks_from_mediapipe(mp_results: Any) -> np.ndarray:
        """
        Convert a MediaPipe Hands result into a (2, 21, 3) float32 frame.

        Preserves the two-hand structure used during training:
            slot 0 → Left hand
            slot 1 → Right hand
        Absent hands are all-zero (meaningful "no hand detected").

        Args:
            mp_results: output of mp.solutions.hands.Hands().process(rgb_frame)

        Returns:
            np.ndarray of shape (2, 21, 3), dtype float32.
        """
        frame_lms = np.zeros((2, 21, 3), dtype=np.float32)
        if not mp_results or not mp_results.multi_hand_landmarks or not mp_results.multi_handedness:
            return frame_lms

        for hand_lms, handedness in zip(
            mp_results.multi_hand_landmarks, mp_results.multi_handedness
        ):
            if not handedness.classification:
                continue
            label = handedness.classification[0].label   # "Left" or "Right"
            slot  = 0 if label == "Left" else 1

            coords = np.zeros((21, 3), dtype=np.float32)
            valid  = True
            for i, lm in enumerate(hand_lms.landmark):
                x, y, z = float(lm.x), float(lm.y), float(lm.z)
                if not (np.isfinite(x) and np.isfinite(y) and np.isfinite(z)):
                    valid = False
                    break
                coords[i] = [x, y, z]

            if valid:
                frame_lms[slot] = coords

        return frame_lms


# ── Global singleton (loaded once at app startup) ─────────────────────────────
isl500_service = ISL500Service()
