"""
Recognition Router
==================
Provides:
  - GET  /api/recognition/status   — model load status
  - WS   /ws/recognition           — live frame → sign prediction WebSocket

WebSocket Protocol (browser → backend)
---------------------------------------
The browser sends a JSON message per batch:

    {
        "landmarks": [[[...]]],   // (F, 2, 21, 3) nested float array
        "top_k":     5            // optional, default 5
    }

WebSocket Protocol (backend → browser)
---------------------------------------
On success:

    {
        "type":             "prediction",
        "label":            "Hello",
        "confidence":       0.912,
        "stable_label":     "Hello",   // smoothed (or null if unstable)
        "stable_confidence": 0.891,
        "top_k":            [...],
        "raw_frame_count":  45,
        "effective_seq_len": 45
    }

On error:

    {
        "type":    "error",
        "message": "..."
    }

On status:

    {
        "type":   "status",
        "loaded": true,
        ...
    }
"""

import logging
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from services.isl500_service import isl500_service, TemporalSmoother

import numpy as np

logger = logging.getLogger("RecognitionRouter")

router = APIRouter(tags=["ISL Recognition"])


@router.get(
    "/api/recognition/status",
    summary="ISL model load status",
    description="Returns whether the ISL500 GRU model is loaded and ready for inference.",
)
async def recognition_status():
    """Model health check for the ISL500 recognition engine."""
    return isl500_service.status()


@router.websocket("/ws/recognition")
async def websocket_recognition(websocket: WebSocket):
    """
    WebSocket endpoint for live ISL sign recognition.

    The browser:
      1. Opens the camera via getUserMedia.
      2. Runs MediaPipe Hands in-browser using @mediapipe/hands (CDN).
      3. Accumulates landmark frames into a rolling buffer.
      4. Sends JSON: {"landmarks": (F,2,21,3), "top_k": 5} every ~200 ms.

    The backend:
      1. Validates the payload.
      2. Runs the ISL500 preprocessing + GRU inference.
      3. Applies temporal smoothing.
      4. Sends back the prediction JSON.
    """
    await websocket.accept()
    logger.info("Recognition WebSocket client connected.")

    # Per-connection temporal smoother (window=10, need 4 matching votes)
    smoother = TemporalSmoother(window=10, min_votes=4)

    # Send immediate model status to the client
    await websocket.send_json({
        "type": "status",
        **isl500_service.status(),
    })

    try:
        while True:
            # Receive JSON payload from browser
            try:
                data = await websocket.receive_json()
            except Exception as recv_exc:
                logger.warning(f"Receive error: {recv_exc}")
                break

            msg_type = data.get("type", "predict")

            # ── Ping / keep-alive ──────────────────────────────────────────────
            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})
                continue

            # ── Status request ─────────────────────────────────────────────────
            if msg_type == "status":
                await websocket.send_json({"type": "status", **isl500_service.status()})
                continue

            # ── Prediction request ─────────────────────────────────────────────
            landmarks_raw = data.get("landmarks")
            if landmarks_raw is None:
                await websocket.send_json({
                    "type": "error",
                    "message": "Missing 'landmarks' field in payload.",
                })
                continue

            if not isl500_service.is_loaded:
                await websocket.send_json({
                    "type": "error",
                    "message": "ISL500 model is not loaded. Check server logs.",
                })
                continue

            # Convert to numpy
            try:
                arr = np.asarray(landmarks_raw, dtype=np.float32)
            except (ValueError, TypeError) as conv_exc:
                await websocket.send_json({
                    "type": "error",
                    "message": f"Could not convert landmarks to float32 array: {conv_exc}",
                })
                continue

            if arr.ndim != 4 or arr.shape[1:] != (2, 21, 3):
                await websocket.send_json({
                    "type": "error",
                    "message": (
                        f"Invalid landmarks shape {list(arr.shape)}. "
                        "Expected (frames, 2, 21, 3)."
                    ),
                })
                continue

            if arr.shape[0] == 0:
                await websocket.send_json({
                    "type": "error",
                    "message": "Received 0 frames. Send at least 1 frame.",
                })
                continue

            top_k = int(data.get("top_k", 5))

            # ── Inference ──────────────────────────────────────────────────────
            try:
                result = isl500_service.predict(arr, top_k=top_k)
            except (ValueError, RuntimeError) as inf_exc:
                await websocket.send_json({
                    "type": "error",
                    "message": str(inf_exc),
                })
                continue
            except Exception as unexpected_exc:
                logger.error(f"Unexpected inference error: {unexpected_exc}", exc_info=True)
                await websocket.send_json({
                    "type": "error",
                    "message": "Internal inference error. See server logs.",
                })
                continue

            # ── Temporal smoothing ─────────────────────────────────────────────
            stable = smoother.push(result["label"], result["confidence"])

            response = {
                "type": "prediction",
                "label": result["label"],
                "confidence": result["confidence"],
                "stable_label": stable["label"] if stable else None,
                "stable_confidence": stable["confidence"] if stable else None,
                "top_k": result["top_k"],
                "raw_frame_count": result["raw_frame_count"],
                "effective_seq_len": result["effective_seq_len"],
            }

            await websocket.send_json(response)

    except WebSocketDisconnect:
        logger.info("Recognition WebSocket client disconnected normally.")
    except Exception as exc:
        logger.error(f"Recognition WebSocket error: {exc}", exc_info=True)
    finally:
        logger.info("Recognition WebSocket connection closed.")
