"""
Unit tests for the ISL500 inference service.

Covers:
  - model loading from the project-internal checkpoint
  - input validation (shape, dims, non-finite rejection)
  - inference on synthetic and (when available) real landmark data
  - integration with the temporal smoother contract
"""

import glob
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.isl500_service import isl500_service, TemporalSmoother
from config import ISL_CHECKPOINT_PATH


@pytest.fixture(scope="module")
def loaded_service():
    ok = isl500_service.load(ISL_CHECKPOINT_PATH)
    assert ok, f"Model failed to load: {isl500_service.load_error}"
    return isl500_service


def _synthetic_sequence(frames=30):
    """A synthetic single-hand MediaPipe-like sequence."""
    lm = np.zeros((frames, 2, 21, 3), dtype=np.float32)
    lm[5:25, 1, 0]  = [0.5, 0.5, 0.0]
    lm[5:25, 1, 8]  = [0.6, 0.3, 0.1]
    lm[5:25, 1, 12] = [0.55, 0.28, 0.1]
    lm[5:25, 1, 4]  = [0.45, 0.4, 0.05]
    return lm


def test_service_loads_project_internal_checkpoint(loaded_service):
    st = loaded_service.status()
    assert st["loaded"] is True
    assert st["num_classes"] == 500
    assert st["checkpoint"] == "best_model.pt"
    assert "sign-to-speech" in str(loaded_service._checkpoint_path)


def test_predict_synthetic(loaded_service):
    res = loaded_service.predict(_synthetic_sequence(), top_k=5)
    assert isinstance(res["label"], str) and res["label"]
    assert 0.0 <= res["confidence"] <= 1.0
    assert res["class_id"] in range(500)
    assert len(res["top_k"]) == 5
    assert all(0.0 <= t["confidence"] <= 1.0 for t in res["top_k"])
    # 20 of 30 frames contain a hand (indices 5..24)
    assert res["effective_seq_len"] == 20


def test_predict_accepts_preflattened_2d(loaded_service):
    seq = _synthetic_sequence().reshape(30, 126)
    res = loaded_service.predict(seq, top_k=3)
    assert isinstance(res["label"], str)
    assert len(res["top_k"]) == 3


def test_predict_rejects_wrong_ndim(loaded_service):
    with pytest.raises(ValueError):
        loaded_service.predict(np.zeros((10, 5), dtype=np.float32))


def test_predict_rejects_wrong_per_frame_shape(loaded_service):
    with pytest.raises(ValueError):
        loaded_service.predict(np.zeros((10, 2, 20, 3), dtype=np.float32))


def test_predict_rejects_wrong_feature_dim(loaded_service):
    with pytest.raises(ValueError):
        loaded_service.predict(np.zeros((10, 120), dtype=np.float32))


def test_predict_rejects_non_finite(loaded_service):
    seq = _synthetic_sequence()
    seq[3, 1, 5, 0] = np.nan
    with pytest.raises(ValueError):
        loaded_service.predict(seq)


def test_predict_real_fixture_when_available(loaded_service):
    files = sorted(glob.glob(
        os.path.join(os.path.dirname(__file__), "..", "data", "custom_raw", "*.npz")
    ))
    if not files:
        pytest.skip("No custom_raw .npz landmark fixtures available")

    with np.load(files[0], allow_pickle=True) as z:
        key = "landmarks" if "landmarks" in z.files else z.files[0]
        lm = z[key].astype(np.float32)

    res = loaded_service.predict(lm, top_k=5)
    assert res["label"] in [t["label"] for t in res["top_k"]]
    assert 0.0 <= res["confidence"] <= 1.0
    assert 1 <= res["effective_seq_len"] <= 150


def test_smoother_requires_majority_before_stable():
    s = TemporalSmoother(window=10, min_votes=4)
    out = None
    for _ in range(3):
        out = s.push("Label", 0.9)
    assert out is None
    out = s.push("Label", 0.9)
    assert out is not None and out["label"] == "Label"
