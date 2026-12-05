"""
Unit tests for the ISL landmark preprocessing pipeline.

These tests pin the exact behavior the trained ISL500 GRU model
depends on:
  - frames where BOTH hands are absent are dropped; single-hand
    frames are kept
  - per-hand wrist centering and scale normalization
  - (2, 21, 3) frames flatten to 126-dim vectors in a fixed order
  - sequences are padded (post) / truncated (front) to 150 frames
"""

import os
import sys

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.isl_preprocessing import (
    remove_empty_frames,
    normalize_landmarks,
    flatten_frames,
    pad_or_truncate,
    preprocess_sample,
)


def _hand(scale=1.0, offset=(0.0, 0.0, 0.0)):
    """Build one (21, 3) hand with wrist at origin and known spread."""
    h = np.zeros((21, 3), dtype=np.float32)
    h[0] = [0.0, 0.0, 0.0]                      # wrist
    for i in range(1, 21):
        h[i] = [
            offset[0] + scale * i / 20.0,
            offset[1] + scale * i / 25.0,
            offset[2] + 0.0,
        ]
    return h


def test_remove_empty_frames_drops_both_empty_only():
    data = np.zeros((6, 2, 21, 3), dtype=np.float32)
    # frame 1: only hand 0 present
    data[1, 0] = _hand()
    # frame 3: only hand 1 present
    data[3, 1] = _hand()
    # frames 0, 2, 4, 5: both absent

    out = remove_empty_frames(data)
    assert out.shape[0] == 2, "Only the two single-hand frames must survive"
    assert np.any(out[0, 0] != 0) and np.all(out[0, 1] == 0)
    assert np.all(out[1, 0] == 0) and np.any(out[1, 1] != 0)


def test_normalize_landmarks_centers_wrist_and_scales():
    data = np.zeros((1, 2, 21, 3), dtype=np.float32)
    # hand 0: wrist at (0.4, 0.6, 0), spread 1.0
    data[0, 0] = _hand(scale=1.0, offset=(0.4, 0.6, 0.0))
    # hand 1: absent
    out = normalize_landmarks(data)

    hand = out[0, 0]
    assert np.allclose(hand[0], 0.0), "Wrist must be at the origin"
    dists = np.linalg.norm(hand, axis=-1)
    assert np.isclose(dists.max(), 1.0, atol=1e-6), "Max wrist distance must be 1.0"
    assert np.all(out[0, 1] == 0), "Absent hand must stay all-zero"


def test_flatten_frames_fixed_order():
    data = np.zeros((2, 2, 21, 3), dtype=np.float32)
    data[:, 0] = _hand(scale=1.0)               # hand 0
    data[:, 1] = _hand(scale=2.0)                # hand 1

    flat = flatten_frames(data)
    assert flat.shape == (2, 126)
    # hand 0 occupies positions 0..62, hand 1 occupies 63..125
    assert np.allclose(flat[0, 0:63], data[0, 0].reshape(-1))
    assert np.allclose(flat[0, 63:126], data[0, 1].reshape(-1))


def test_pad_or_truncate():
    # Truncation keeps the FIRST frames
    seq = np.arange(200 * 4, dtype=np.float32).reshape(200, 4)
    out = pad_or_truncate(seq, max_seq_len=150)
    assert out.shape == (150, 4)
    assert out[0, 0] == 0.0 and out[149, 0] == 149 * 4

    # Padding appends zeros AFTER real frames
    seq = np.ones((30, 4), dtype=np.float32)
    out = pad_or_truncate(seq, max_seq_len=150)
    assert out.shape == (150, 4)
    assert np.all(out[:30] == 1.0)
    assert np.all(out[30:] == 0.0)


def test_preprocess_sample_end_to_end():
    data = np.zeros((40, 2, 21, 3), dtype=np.float32)
    data[10:35, 1] = _hand(scale=1.5, offset=(0.3, 0.7, 0.0))

    out = preprocess_sample(data, max_seq_len=150)
    assert out.shape == (150, 126)
    assert out.dtype == np.float32
    assert np.all(np.isfinite(out)), "No NaN/Inf may escape the pipeline"
    # 25 real frames -> rows 25..149 must be padding
    assert np.all(out[25:] == 0.0)


def test_preprocess_sample_all_empty_keeps_array():
    data = np.zeros((5, 2, 21, 3), dtype=np.float32)
    # Defensive fallback returns the input unchanged (documented behavior)
    out = remove_empty_frames(data)
    assert out.shape == data.shape
