"""
Frontend asset sanity tests.

These run the recognition UI contract checks that CI can perform
without a browser: required DOM element IDs, required client
functions, CDN/script wiring, and the presence of the section
styles. They catch accidental deletion or renaming of frontend
pieces that the automated browser tests cannot cover here.
"""

import os
import re

import pytest

STATIC = os.path.join(os.path.dirname(__file__), "..", "static")

REQUIRED_ELEMENT_IDS = [
    "recSection",            # section container
    "rec-video",             # camera feed
    "rec-canvas",            # landmark overlay
    "rec-camera-placeholder",
    "rec-btn-start",         # start camera
    "rec-btn-stop",          # stop camera
    "rec-raw-label",         # current prediction
    "rec-raw-conf",
    "rec-conf-bar-fill",     # confidence bar
    "rec-stable-label",      # smoothed prediction
    "rec-stable-conf",
    "rec-topk-list",         # top-5 candidates
    "rec-sentence",          # recognized sentence
    "rec-btn-speak",         # TTS controls
    "rec-btn-stop-speak",
    "rec-btn-clear",
    "rec-hand-indicator",    # hand detection badge
    "rec-active-frames",
    "rec-status-msg",        # status line
    "rec-model-dot",         # model / WS status pills
    "rec-model-text",
    "rec-ws-dot",
    "rec-ws-text",
]

REQUIRED_JS_FUNCTIONS = [
    "recStartCamera",
    "recStopCamera",
    "recSpeak",
    "recStopSpeak",
    "recClearText",
    "recConnectWS",
    "sendLandmarksToBackend",
    "processMediaPipeResults",
    "updateStableDisplay",
    "displayPrediction",
]


@pytest.fixture(scope="module")
def index_html():
    path = os.path.join(STATIC, "index.html")
    with open(path, encoding="utf-8") as f:
        return f.read()


@pytest.fixture(scope="module")
def recognition_js():
    path = os.path.join(STATIC, "recognition.js")
    with open(path, encoding="utf-8") as f:
        return f.read()


@pytest.fixture(scope="module")
def style_css():
    path = os.path.join(STATIC, "style.css")
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_required_dom_elements_present(index_html):
    missing = [el for el in REQUIRED_ELEMENT_IDS if f'id="{el}"' not in index_html]
    assert not missing, f"index.html is missing elements: {missing}"


def test_mediapipe_cdn_wired(index_html):
    assert "@mediapipe/hands" in index_html, "MediaPipe Hands CDN missing"
    assert "drawing_utils" in index_html, "drawing_utils CDN missing"


def test_recognition_script_wired(index_html):
    assert '"/static/recognition.js' in index_html, "recognition.js not referenced"


def test_required_client_functions(recognition_js):
    missing = [fn for fn in REQUIRED_JS_FUNCTIONS
               if not re.search(rf"function\s+{fn}\s*\(", recognition_js)]
    assert not missing, f"recognition.js is missing functions: {missing}"


def test_client_uses_browser_apis(recognition_js):
    assert "navigator.mediaDevices.getUserMedia" in recognition_js
    assert "speechSynthesis" in recognition_js
    assert "new WebSocket" in recognition_js
    # The backend must never capture the user's camera itself
    assert "VideoCapture" not in recognition_js


def test_recognition_styles_present(style_css):
    for cls in [".rec-section", ".rec-viewport-wrap", ".rec-conf-bar",
                ".rec-topk-row", ".rec-sentence-panel"]:
        assert cls in style_css, f"style.css missing rule {cls}"


def test_hand_slot_convention_documented(recognition_js):
    # slot 0 = Left, slot 1 = Right — the training convention
    assert "=== 'Left' ? 0 : 1" in recognition_js, (
        "Hand-slot assignment (Left=0, Right=1) must match training"
    )
