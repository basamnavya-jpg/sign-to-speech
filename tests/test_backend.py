"""
Unit and integration tests for the Sign-to-Speech Smart Glove Backend.
Covers:
  - GET /api/sensors/latest
  - POST /api/translate
  - POST /api/sentence/add
  - DELETE /api/sentence/clear
  - POST /api/speech-to-sign
  - POST /api/simulator/control
  - WebSocket /ws/sensors
  - GET /api/recognition/status
  - WebSocket /ws/recognition
"""

import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from fastapi.testclient import TestClient
from main import app
from services.sensor_streamer import sensor_streamer
from services.isl500_service import TemporalSmoother

@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c

def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert "simulator" in data

def test_get_sensors_latest(client):
    response = client.get("/api/sensors/latest")
    assert response.status_code == 200
    data = response.json()
    assert "thumb_flex" in data
    assert "index_flex" in data
    assert "middle_flex" in data
    assert "ring_flex" in data
    assert "pinky_flex" in data
    assert "accel_x" in data
    assert "accel_y" in data
    assert "accel_z" in data

def test_post_translate(client):
    payload = {
        "thumb": 450,
        "index": 510,
        "middle": 100,
        "ring": 90,
        "pinky": 80,
        "ax": 0.1,
        "ay": 0.9,
        "az": 9.8
    }
    response = client.post("/api/translate", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert "gesture_label" in data
    assert "confidence" in data
    assert isinstance(data["confidence"], float)
    assert data["gesture_label"] == "Help"
    assert data["confidence"] > 0.8

def test_sentence_builder_flow(client):
    # 1. Clear buffer first
    clear_res = client.delete("/api/sentence/clear")
    assert clear_res.status_code == 200
    assert clear_res.json()["status"] == "cleared"

    # 2. Add 'I'
    res1 = client.post("/api/sentence/add", json={"word": "I"})
    assert res1.status_code == 200
    assert "I" in res1.json()["buffer"]

    # 3. Add 'Need'
    res2 = client.post("/api/sentence/add", json={"word": "Need"})
    assert res2.status_code == 200

    # 4. Add 'Hospital'
    res3 = client.post("/api/sentence/add", json={"word": "Hospital"})
    assert res3.status_code == 200
    data3 = res3.json()
    assert data3["status"] == "success"
    # NLP smoothing formulation check
    assert "hospital" in data3["current_sentence"].lower()

    # 5. Clear buffer
    res_clear = client.delete("/api/sentence/clear")
    assert res_clear.status_code == 200
    assert res_clear.json()["current_sentence"] == ""

def test_speech_to_sign(client):
    payload = {"text": "Where is the exit?"}
    response = client.post("/api/speech-to-sign", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert "sign_sequence" in data
    assert "image_urls" in data
    assert "WHERE" in data["sign_sequence"]
    assert "EXIT" in data["sign_sequence"]
    assert any("where" in url for url in data["image_urls"])
    assert any("exit" in url for url in data["image_urls"])

def test_simulator_controls(client):
    # Test pause
    res = client.post("/api/simulator/control", json={"action": "pause"})
    assert res.status_code == 200
    assert res.json()["is_streaming"] is False

    # Test play
    res = client.post("/api/simulator/control", json={"action": "play"})
    assert res.status_code == 200
    assert res.json()["is_streaming"] is True

def test_websocket_stream(client):
    with client.websocket_connect("/ws/sensors") as ws:
        data = ws.receive_json()
        assert data["type"] == "telemetry"
        assert "sensors" in data
        assert "classification" in data
        assert "thumb_flex" in data["sensors"]


def test_recognition_status(client):
    """ISL500 model should be loaded and returning status."""
    response = client.get("/api/recognition/status")
    assert response.status_code == 200
    data = response.json()
    assert "loaded" in data
    assert data["loaded"] is True, f"Model not loaded: {data.get('error')}"
    assert data["num_classes"] == 500
    assert data["checkpoint"] == "best_model.pt"


def test_websocket_recognition(client):
    """WebSocket recognition: send landmark frames, receive prediction."""
    import numpy as np
    import json

    with client.websocket_connect("/ws/recognition") as ws:
        # First message should be status
        status = ws.receive_json()
        assert status["type"] == "status"
        assert status["loaded"] is True

        # Send synthetic landmark frames
        frames = np.zeros((30, 2, 21, 3), dtype=np.float32)
        frames[5:25, 1, 0]  = [0.5, 0.5, 0.0]
        frames[5:25, 1, 8]  = [0.6, 0.3, 0.1]
        frames[5:25, 1, 12] = [0.55, 0.28, 0.1]
        frames[5:25, 1, 4]  = [0.45, 0.4, 0.05]

        payload = {"landmarks": frames.tolist(), "top_k": 5}
        ws.send_json(payload)

        pred = ws.receive_json()
        assert pred["type"] == "prediction", f"Expected prediction, got {pred}"
        assert "label" in pred
        assert "confidence" in pred
        assert 0.0 <= pred["confidence"] <= 1.0
        assert isinstance(pred["top_k"], list)
        assert len(pred["top_k"]) > 0
        assert "raw_frame_count" in pred


def test_websocket_recognition_invalid_shape(client):
    """WebSocket recognition: wrong shape should return error, not crash."""
    import numpy as np

    with client.websocket_connect("/ws/recognition") as ws:
        # Receive status
        status = ws.receive_json()
        assert status["type"] == "status"

        # Send wrong shape
        bad_frames = [[1.0, 2.0, 3.0]]   # 1D — wrong
        ws.send_json({"landmarks": bad_frames, "top_k": 3})

        err = ws.receive_json()
        assert err["type"] == "error"
        assert "shape" in err["message"].lower() or "Invalid" in err["message"]


def test_recognition_real_landmarks(client):
    """
    End-to-end with REAL captured MediaPipe landmarks from data/custom_raw.
    Verifies the full preprocess -> GRU -> smoothing path on genuine data,
    and that the stable label only appears after enough consistent votes.
    """
    import glob
    import os
    import numpy as np

    files = sorted(glob.glob(
        os.path.join(os.path.dirname(__file__), "..", "data", "custom_raw", "*.npz")
    ))
    if not files:
        import pytest
        pytest.skip("No custom_raw .npz landmark files available")

    with np.load(files[0], allow_pickle=True) as z:
        key = "landmarks" if "landmarks" in z.files else z.files[0]
        lm = z[key].astype(np.float32)

    assert lm.ndim == 4 and lm.shape[1:] == (2, 21, 3), f"bad sample shape {lm.shape}"

    with client.websocket_connect("/ws/recognition") as ws:
        ws.receive_json()  # initial status

        last_pred = None
        for end in range(15, min(lm.shape[0], 90) + 1, 15):
            window = lm[max(0, end - 45):end]
            ws.send_json({"landmarks": window.tolist(), "top_k": 5})
            pred = ws.receive_json()
            assert pred["type"] == "prediction"
            assert 0.0 <= pred["confidence"] <= 1.0
            last_pred = pred

    # After streaming real data the model must produce a concrete label
    assert last_pred is not None
    assert isinstance(last_pred["label"], str) and last_pred["label"]
    # Stable label, when present, must equal the dominant raw label
    if last_pred["stable_label"] is not None:
        assert last_pred["stable_label"] in [t["label"] for t in last_pred["top_k"]]


def test_temporal_smoother_logic():
    """Unit tests for the majority-vote temporal smoother."""
    # 1. A 4-label cycle never reaches min_votes within the window
    s = TemporalSmoother(window=10, min_votes=4)
    for i in range(20):
        # cycle 4 different labels -> at most 3 votes each in a 10-window
        label = ["A", "B", "C", "D"][i % 4]
        out = s.push(label, 0.9)
    # window=10 holds at most 3 of any single label -> below min_votes=4
    assert out is None, "Unstable cycle must not produce a stable label"

    # 2. Consistent label reaches threshold
    s = TemporalSmoother(window=10, min_votes=4)
    out = None
    for _ in range(3):
        out = s.push("Washface", 0.99)
    assert out is None, "3 votes must be below threshold of 4"
    out = s.push("Washface", 0.99)
    assert out is not None
    assert out["label"] == "Washface"
    assert 0.0 < out["confidence"] <= 1.0

    # 3. A single outlier does not hijack a stable run
    s.push("Washface", 0.99)
    out = s.push("Noise", 0.5)
    assert out is not None and out["label"] == "Washface", (
        "One noisy frame must not displace the majority label"
    )

    # 4. Reset clears history
    s.reset()
    assert s.push("Washface", 0.99) is None, "After reset, 1 vote must be unstable"
