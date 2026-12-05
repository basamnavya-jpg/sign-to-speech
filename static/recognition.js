/**
 * recognition.js  — v2 (production-ready)
 * ========================================
 * Live ISL Sign Language Recognition via webcam + MediaPipe + WebSocket.
 *
 * Pipeline:
 *   Browser camera  →  MediaPipe Hands (CDN 0.4.x)  →  landmark buffer (rolling 45 frames)
 *   →  WebSocket JSON  →  FastAPI ISL500 GRU model  →  prediction JSON
 *   →  display + Web Speech API TTS
 *
 * MediaPipe Hands runs entirely in the browser using the CDN WASM build,
 * so the backend never touches cv2 or the system camera.
 *
 * The backend WebSocket receives:
 *   { landmarks: (F, 2, 21, 3), top_k: 5 }
 *
 * And responds with:
 *   { type: "prediction", label, confidence, stable_label, stable_confidence, top_k }
 *
 * Hand-slot convention (matches ISL500 training data):
 *   frame[0] = Left hand   (slot 0)
 *   frame[1] = Right hand  (slot 1)
 *
 * MediaPipe JS 0.4.x reports handedness in multiHandedness[i].label ("Left"/"Right")
 * on the unmirrored video frame.  CSS mirror (transform: scaleX(-1)) is display-only
 * and does not affect what MediaPipe processes.
 */

// ── State ──────────────────────────────────────────────────────────────────────
const REC = {
  ws: null,
  wsReady: false,
  camera: null,
  mediapipeHands: null,
  animFrame: null,
  isRunning: false,
  isSpeaking: false,

  // Rolling landmark buffer — each entry is a (2, 21, 3) nested array
  landmarkBuffer: [],
  BUFFER_MAX: 45,
  SEND_EVERY_MS: 220,      // send to backend every ~220 ms
  MIN_ACTIVE_FRAMES: 10,   // minimum non-zero frames before sending

  // Prediction state
  lastLabel: null,
  lastStableLabel: null,       // last stable label shown in UI
  lastStableSentTime: 0,       // timestamp when lastStableLabel was last confirmed
  STABLE_RESET_MS: 2500,       // ms after which same stable label can fire again
  sentenceWords: [],
  lastAddedWord: null,
  lastAddedTime: 0,
  DEBOUNCE_MS: 1800,            // ignore same word repeated within 1.8 s
  CONF_THRESHOLD: 0.35,         // minimum stable confidence to show/append

  // TTS state
  speechSynthesis: window.speechSynthesis || null,
  speechVoice: null,
  lastSpokenSentence: '',

  // MediaPipe frame data (for canvas overlay)
  lastHandData: null,

  // Timing
  _sendIntervalId: null,
  _wsReconnectTimer: null,
};

// ── DOM helpers ───────────────────────────────────────────────────────────────
function recEl(id) { return document.getElementById(id); }

function setStatus(msg, type = 'info') {
  const el = recEl('rec-status-msg');
  if (!el) return;
  el.textContent = msg;
  el.className = `rec-status-msg rec-status-${type}`;
}

function setModelStatus(loaded, msg) {
  const dot = recEl('rec-model-dot');
  const txt = recEl('rec-model-text');
  if (!dot || !txt) return;
  dot.className = `rec-model-dot ${loaded ? 'dot-green' : 'dot-red'}`;
  txt.textContent = msg;
}

function setWsStatus(connected) {
  const dot = recEl('rec-ws-dot');
  const txt = recEl('rec-ws-text');
  if (!dot || !txt) return;
  dot.className = `rec-model-dot ${connected ? 'dot-green' : 'dot-orange'}`;
  txt.textContent = connected ? 'WebSocket connected' : 'WebSocket disconnected';
}

function showPlaceholder(show) {
  const ph = recEl('rec-camera-placeholder');
  if (ph) ph.style.display = show ? 'flex' : 'none';
}

// ── WebSocket ─────────────────────────────────────────────────────────────────
function recConnectWS() {
  // Avoid creating a new socket while one is still open or connecting
  if (REC.ws) {
    const s = REC.ws.readyState;
    if (s === WebSocket.OPEN || s === WebSocket.CONNECTING || s === WebSocket.CLOSING) {
      return;
    }
  }

  const protocol = location.protocol === 'https:' ? 'wss' : 'ws';
  const url = `${protocol}://${location.host}/ws/recognition`;

  setWsStatus(false);
  try {
    REC.ws = new WebSocket(url);
  } catch (e) {
    console.error('[recognition] WebSocket constructor failed:', e);
    scheduleReconnect();
    return;
  }

  REC.ws.onopen = () => {
    REC.wsReady = true;
    if (REC._wsReconnectTimer) {
      clearTimeout(REC._wsReconnectTimer);
      REC._wsReconnectTimer = null;
    }
    setWsStatus(true);
    setStatus('WebSocket connected. Start the camera to begin.', 'info');
    // Ask for model status immediately
    REC.ws.send(JSON.stringify({ type: 'status' }));
  };

  REC.ws.onclose = (evt) => {
    REC.wsReady = false;
    setWsStatus(false);
    console.log(`[recognition] WebSocket closed (code=${evt.code})`);
    scheduleReconnect();
  };

  REC.ws.onerror = () => {
    // onerror always fires before onclose; just log it
    console.warn('[recognition] WebSocket error');
  };

  REC.ws.onmessage = (evt) => {
    try {
      const data = JSON.parse(evt.data);
      handleServerMessage(data);
    } catch (e) {
      console.warn('[recognition] ws parse error:', e);
    }
  };
}

function scheduleReconnect() {
  if (REC._wsReconnectTimer) return;   // already scheduled
  REC._wsReconnectTimer = setTimeout(() => {
    REC._wsReconnectTimer = null;
    recConnectWS();
  }, 2500);
}

function handleServerMessage(data) {
  if (data.type === 'status') {
    setModelStatus(data.loaded, data.loaded
      ? `Model ready · ${data.num_classes} ISL classes · ${data.device}`
      : `Model not loaded: ${data.error || 'unknown error'}`
    );
    return;
  }

  if (data.type === 'pong') return;

  if (data.type === 'error') {
    console.warn('[recognition] server error:', data.message);
    setStatus(`Server: ${data.message}`, 'error');
    return;
  }

  if (data.type === 'prediction') {
    displayPrediction(data);
  }
}

// ── Camera ────────────────────────────────────────────────────────────────────
async function recStartCamera() {
  const startBtn = recEl('rec-btn-start');
  const stopBtn  = recEl('rec-btn-stop');
  if (startBtn) startBtn.disabled = true;
  setStatus('Requesting camera permission…', 'info');

  // Ensure WS is connected before starting
  if (!REC.wsReady) recConnectWS();

  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' },
      audio: false,
    });

    const video = recEl('rec-video');
    if (!video) throw new Error('Video element not found in DOM');
    video.srcObject = stream;
    REC.camera = stream;
    showPlaceholder(false);

    await new Promise((resolve, reject) => {
      video.onloadedmetadata = resolve;
      video.onerror = reject;
    });
    await video.play();

    await initMediaPipe(video);
    REC.isRunning = true;
    if (stopBtn) stopBtn.disabled = false;
    setStatus('Camera active — perform ISL signs in front of the camera.', 'success');
    startSendLoop();

  } catch (err) {
    if (startBtn) startBtn.disabled = false;
    showPlaceholder(true);
    if (err.name === 'NotAllowedError') {
      setStatus('Camera permission denied. Allow camera access and try again.', 'error');
    } else if (err.name === 'NotFoundError') {
      setStatus('No camera found. Connect a webcam and try again.', 'error');
    } else if (err.name === 'OverconstrainedError') {
      setStatus('Camera constraints not satisfied. Try a different camera.', 'error');
    } else {
      setStatus(`Camera error: ${err.message}`, 'error');
    }
    console.error('[recognition] camera error:', err);
  }
}

function recStopCamera() {
  REC.isRunning = false;
  stopSendLoop();

  if (REC.camera) {
    REC.camera.getTracks().forEach(t => t.stop());
    REC.camera = null;
  }

  const video = recEl('rec-video');
  if (video) video.srcObject = null;
  showPlaceholder(true);

  if (REC.mediapipeHands) {
    try { REC.mediapipeHands.close(); } catch (_) {}
    REC.mediapipeHands = null;
  }

  if (REC.animFrame) {
    cancelAnimationFrame(REC.animFrame);
    REC.animFrame = null;
  }

  REC.landmarkBuffer = [];
  REC.lastHandData = null;

  const startBtn = recEl('rec-btn-start');
  const stopBtn  = recEl('rec-btn-stop');
  if (startBtn) startBtn.disabled = false;
  if (stopBtn)  stopBtn.disabled  = true;

  setStatus('Camera stopped.', 'info');
  clearPredictionDisplay();

  // Clear canvas
  const canvas = recEl('rec-canvas');
  if (canvas) {
    const ctx = canvas.getContext('2d');
    if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
  }
}

// ── MediaPipe Hands (CDN 0.4.x) ───────────────────────────────────────────────
async function initMediaPipe(videoEl) {
  if (!window.Hands) {
    setStatus('MediaPipe Hands library not loaded. Check your internet connection.', 'error');
    return;
  }

  const hands = new window.Hands({
    locateFile: (file) =>
      `https://cdn.jsdelivr.net/npm/@mediapipe/hands@0.4.1646424915/${file}`,
  });

  hands.setOptions({
    maxNumHands: 2,
    modelComplexity: 1,
    minDetectionConfidence: 0.65,
    minTrackingConfidence: 0.55,
  });

  hands.onResults((results) => {
    processMediaPipeResults(results);
  });

  REC.mediapipeHands = hands;

  const canvas = recEl('rec-canvas');
  const ctx    = canvas ? canvas.getContext('2d') : null;

  async function frameLoop() {
    if (!REC.isRunning || !videoEl.srcObject) return;

    // Sync canvas dimensions to video
    const vw = videoEl.videoWidth  || 640;
    const vh = videoEl.videoHeight || 480;
    if (ctx && canvas && (canvas.width !== vw || canvas.height !== vh)) {
      canvas.width  = vw;
      canvas.height = vh;
    }

    // Send the RAW (unmirrored) frame to MediaPipe.
    // The CSS scaleX(-1) on the video element is display-only.
    // MediaPipe sees the natural camera orientation, which matches
    // ISL500 training data handedness convention (slot 0 = Left, slot 1 = Right).
    if (REC.mediapipeHands && videoEl.readyState >= 2) {
      try {
        await REC.mediapipeHands.send({ image: videoEl });
      } catch (e) {
        console.warn('[recognition] MediaPipe send error:', e);
      }
    }

    // Draw skeleton overlay — coordinates must be mirrored to match the
    // CSS-mirrored video display (flip x: draw at (1-lm.x)*w)
    if (ctx && canvas && REC.lastHandData) {
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      drawLandmarks(ctx, REC.lastHandData, canvas.width, canvas.height);
    }

    REC.animFrame = requestAnimationFrame(frameLoop);
  }

  REC.animFrame = requestAnimationFrame(frameLoop);
}

function processMediaPipeResults(results) {
  /**
   * MediaPipe Hands 0.4.x JS API:
   *   results.multiHandLandmarks[i]  — array of 21 {x,y,z} objects for hand i
   *   results.multiHandedness[i]     — { label: "Left"|"Right", score: float }
   *                                    (direct property, NOT .classification[])
   *
   * Hand-slot assignment (matches ISL500 training):
   *   slot 0 = Left hand
   *   slot 1 = Right hand
   *
   * When only one hand is detected, the other slot stays all-zero.
   * This is correct — the model's preprocessing keeps single-hand frames.
   */
  REC.lastHandData = results;

  // Build a (2, 21, 3) frame; initialise both hands to zero
  const frame = [
    Array.from({ length: 21 }, () => [0, 0, 0]),  // slot 0: Left
    Array.from({ length: 21 }, () => [0, 0, 0]),  // slot 1: Right
  ];

  if (results.multiHandLandmarks && results.multiHandedness) {
    const count = Math.min(
      results.multiHandLandmarks.length,
      results.multiHandedness.length
    );

    for (let h = 0; h < count; h++) {
      const landmarks  = results.multiHandLandmarks[h];
      const handedness = results.multiHandedness[h];

      // MediaPipe JS 0.4 provides .label directly
      const handLabel = handedness && handedness.label
        ? handedness.label
        : null;
      if (!handLabel) continue;

      const slot = handLabel === 'Left' ? 0 : 1;

      let valid = true;
      const coords = Array.from({ length: 21 }, () => [0, 0, 0]);
      for (let i = 0; i < 21; i++) {
        const lm = landmarks[i];
        if (!lm || !isFinite(lm.x) || !isFinite(lm.y) || !isFinite(lm.z)) {
          valid = false;
          break;
        }
        coords[i] = [
          parseFloat(lm.x.toFixed(6)),
          parseFloat(lm.y.toFixed(6)),
          parseFloat(lm.z.toFixed(6)),
        ];
      }

      if (valid) {
        frame[slot] = coords;
      }
    }
  }

  // Add to rolling buffer
  REC.landmarkBuffer.push(frame);
  if (REC.landmarkBuffer.length > REC.BUFFER_MAX) {
    REC.landmarkBuffer.shift();
  }

  // Update hand detection indicator
  const numHands = results.multiHandLandmarks ? results.multiHandLandmarks.length : 0;
  updateHandIndicator(numHands);
}

function drawLandmarks(ctx, results, w, h) {
  if (!results || !results.multiHandLandmarks) return;
  const connections = window.HAND_CONNECTIONS || [];

  for (const landmarks of results.multiHandLandmarks) {
    if (!landmarks) continue;

    // Connections — mirror X to match CSS scaleX(-1) on the video
    ctx.strokeStyle = 'rgba(0, 220, 170, 0.8)';
    ctx.lineWidth = 2;
    for (const [a, b] of connections) {
      const lA = landmarks[a];
      const lB = landmarks[b];
      if (!lA || !lB) continue;
      ctx.beginPath();
      ctx.moveTo((1 - lA.x) * w, lA.y * h);
      ctx.lineTo((1 - lB.x) * w, lB.y * h);
      ctx.stroke();
    }

    // Landmark dots
    for (const lm of landmarks) {
      if (!lm) continue;
      ctx.beginPath();
      ctx.arc((1 - lm.x) * w, lm.y * h, 3.5, 0, 2 * Math.PI);
      ctx.fillStyle = 'rgba(255, 90, 60, 0.9)';
      ctx.fill();
    }
  }
}

// ── Send loop ─────────────────────────────────────────────────────────────────
function startSendLoop() {
  stopSendLoop();
  REC._sendIntervalId = setInterval(sendLandmarksToBackend, REC.SEND_EVERY_MS);
}

function stopSendLoop() {
  if (REC._sendIntervalId) {
    clearInterval(REC._sendIntervalId);
    REC._sendIntervalId = null;
  }
}

function sendLandmarksToBackend() {
  if (!REC.wsReady || !REC.ws || REC.ws.readyState !== WebSocket.OPEN) {
    // Try to reconnect if WS dropped
    if (!REC.wsReady) scheduleReconnect();
    return;
  }
  if (REC.landmarkBuffer.length < REC.MIN_ACTIVE_FRAMES) return;

  // Count active (non-zero) frames
  let activeFrames = 0;
  for (const frame of REC.landmarkBuffer) {
    const hasHand = frame.some(hand =>
      hand.some(lm => lm[0] !== 0 || lm[1] !== 0 || lm[2] !== 0)
    );
    if (hasHand) activeFrames++;
  }
  if (activeFrames < REC.MIN_ACTIVE_FRAMES) return;

  const payload = {
    landmarks: REC.landmarkBuffer.slice(),
    top_k: 5,
  };

  try {
    REC.ws.send(JSON.stringify(payload));
  } catch (e) {
    console.warn('[recognition] ws send error:', e);
    REC.wsReady = false;
  }
}

// ── Display prediction ────────────────────────────────────────────────────────
function displayPrediction(data) {
  const label      = data.label;
  const conf       = data.confidence;
  const stable     = data.stable_label;
  const stableConf = data.stable_confidence;

  // Raw prediction (every frame)
  const rawLabel = recEl('rec-raw-label');
  const rawConf  = recEl('rec-raw-conf');
  if (rawLabel) rawLabel.textContent = label || '—';
  if (rawConf)  rawConf.textContent  = conf != null ? `${(conf * 100).toFixed(1)}%` : '—';

  updateConfBar(conf || 0);
  updateTopK(data.top_k || []);

  const framesEl = recEl('rec-active-frames');
  if (framesEl && data.effective_seq_len != null) {
    framesEl.textContent = `${data.effective_seq_len} active frames`;
  }

  // Only show and append stable predictions above the threshold
  if (stable && stableConf != null && stableConf >= REC.CONF_THRESHOLD) {
    updateStableDisplay(stable, stableConf);
  }
}

function updateStableDisplay(label, conf) {
  const el     = recEl('rec-stable-label');
  const confEl = recEl('rec-stable-conf');
  if (!el) return;

  const now = Date.now();
  const isNewLabel   = label !== REC.lastStableLabel;
  const isExpired    = (now - REC.lastStableSentTime) > REC.STABLE_RESET_MS;
  const isNewSign    = isNewLabel || isExpired;

  // Update the visual display on any change
  if (isNewLabel) {
    el.textContent = label;
    if (confEl) confEl.textContent = `${(conf * 100).toFixed(0)}%`;
    el.classList.add('rec-label-flash');
    setTimeout(() => el.classList.remove('rec-label-flash'), 600);
    REC.lastStableLabel   = label;
    REC.lastStableSentTime = now;
  }

  // Sentence append: triggered for new labels OR same label after debounce
  if (isNewSign) {
    const timeSinceAdded = now - REC.lastAddedTime;
    const isDifferentWord = label !== REC.lastAddedWord;
    const isDebounceExpired = timeSinceAdded > REC.DEBOUNCE_MS;

    if (isDifferentWord || isDebounceExpired) {
      appendToSentence(label);
      REC.lastAddedWord  = label;
      REC.lastAddedTime  = now;
    }
  }
}

function appendToSentence(word) {
  if (!word || word.toLowerCase() === 'none') return;
  REC.sentenceWords.push(word);
  renderSentence();
}

function renderSentence() {
  const el = recEl('rec-sentence');
  if (!el) return;
  el.textContent = REC.sentenceWords.join(' ');
  // Scroll to end
  el.scrollLeft = el.scrollWidth;
}

function updateConfBar(conf) {
  const bar = recEl('rec-conf-bar-fill');
  if (!bar) return;
  const pct = Math.round(conf * 100);
  bar.style.width = `${pct}%`;
  bar.className = 'rec-conf-fill';
  if (pct >= 70) bar.classList.add('conf-high');
  else if (pct >= 40) bar.classList.add('conf-mid');
  else bar.classList.add('conf-low');
}

function updateHandIndicator(count) {
  const el = recEl('rec-hand-indicator');
  if (!el) return;
  if (count === 0) {
    el.textContent = 'No hands detected';
    el.className   = 'rec-hand-ind rec-hand-none';
  } else if (count === 1) {
    el.textContent = '1 hand detected';
    el.className   = 'rec-hand-ind rec-hand-one';
  } else {
    el.textContent = '2 hands detected';
    el.className   = 'rec-hand-ind rec-hand-two';
  }
}

function updateTopK(topk) {
  const container = recEl('rec-topk-list');
  if (!container) return;
  container.innerHTML = '';
  topk.slice(0, 5).forEach((item, i) => {
    const pct = (item.confidence * 100).toFixed(1);
    const row = document.createElement('div');
    row.className = `rec-topk-row ${i === 0 ? 'topk-first' : ''}`;
    // Use textContent for safety (no XSS risk on label names, but good practice)
    const rank  = document.createElement('span');
    rank.className   = 'rec-topk-rank';
    rank.textContent = `${i + 1}`;
    const lbl   = document.createElement('span');
    lbl.className   = 'rec-topk-label';
    lbl.textContent = item.label;
    const pctEl = document.createElement('span');
    pctEl.className   = 'rec-topk-conf';
    pctEl.textContent = `${pct}%`;
    row.appendChild(rank);
    row.appendChild(lbl);
    row.appendChild(pctEl);
    container.appendChild(row);
  });
}

function clearPredictionDisplay() {
  ['rec-raw-label', 'rec-raw-conf', 'rec-stable-label', 'rec-stable-conf', 'rec-active-frames']
    .forEach(id => {
      const el = recEl(id);
      if (el) el.textContent = '—';
    });
  updateConfBar(0);
  const topk = recEl('rec-topk-list');
  if (topk) topk.innerHTML = '';
}

// ── TTS ───────────────────────────────────────────────────────────────────────
function recSpeak(textOverride) {
  if (!REC.speechSynthesis) {
    setStatus('Text-to-speech is not supported in this browser.', 'error');
    return;
  }

  const text = (textOverride || REC.sentenceWords.join(' ')).trim();
  if (!text) {
    setStatus('No text to speak. Perform some signs first.', 'info');
    return;
  }

  // Cancel any ongoing speech before starting new utterance
  if (REC.isSpeaking) {
    REC.speechSynthesis.cancel();
  }

  const utterance       = new SpeechSynthesisUtterance(text);
  utterance.lang        = 'en-IN';
  utterance.rate        = 0.95;
  utterance.pitch       = 1.0;
  utterance.volume      = 1.0;
  if (REC.speechVoice) utterance.voice = REC.speechVoice;

  utterance.onstart = () => {
    REC.isSpeaking = true;
    const btn = recEl('rec-btn-speak');
    if (btn) btn.textContent = '🔊 Speaking…';
  };

  utterance.onend = () => {
    REC.isSpeaking           = false;
    REC.lastSpokenSentence   = text;
    const btn = recEl('rec-btn-speak');
    if (btn) btn.textContent = '🔊 Speak';
  };

  utterance.onerror = (evt) => {
    REC.isSpeaking = false;
    const btn = recEl('rec-btn-speak');
    if (btn) btn.textContent = '🔊 Speak';
    // 'interrupted' is normal when Stop is clicked; don't log as error
    if (evt.error !== 'interrupted') {
      console.warn('[recognition] TTS error:', evt.error);
    }
  };

  REC.speechSynthesis.speak(utterance);
}

function recStopSpeak() {
  if (REC.speechSynthesis) {
    REC.speechSynthesis.cancel();
  }
  REC.isSpeaking = false;
  const btn = recEl('rec-btn-speak');
  if (btn) btn.textContent = '🔊 Speak';
}

function recClearText() {
  REC.sentenceWords     = [];
  REC.lastAddedWord     = null;
  REC.lastAddedTime     = 0;
  REC.lastStableLabel   = null;
  REC.lastStableSentTime = 0;
  renderSentence();
  clearPredictionDisplay();
  REC.lastHandData = null;
}

// ── Voice initialisation ──────────────────────────────────────────────────────
function initVoices() {
  if (!REC.speechSynthesis) return;

  function pickVoice() {
    const voices = REC.speechSynthesis.getVoices();
    REC.speechVoice =
      voices.find(v => v.lang === 'en-IN') ||
      voices.find(v => v.lang.startsWith('en-')) ||
      voices.find(v => v.lang.startsWith('en')) ||
      (voices.length > 0 ? voices[0] : null);
  }

  pickVoice();
  if (typeof REC.speechSynthesis.onvoiceschanged !== 'undefined') {
    REC.speechSynthesis.onvoiceschanged = pickVoice;
  }
}

// ── Initialise on DOMContentLoaded ────────────────────────────────────────────
function initRecognitionSection() {
  // Show placeholder initially
  showPlaceholder(true);

  // Connect WebSocket
  recConnectWS();

  // Init voices
  initVoices();

  // Wire buttons
  const startBtn   = recEl('rec-btn-start');
  const stopBtn    = recEl('rec-btn-stop');
  const speakBtn   = recEl('rec-btn-speak');
  const stopSpkBtn = recEl('rec-btn-stop-speak');
  const clearBtn   = recEl('rec-btn-clear');

  if (startBtn)   startBtn.addEventListener('click', recStartCamera);
  if (stopBtn) {
    stopBtn.disabled = true;
    stopBtn.addEventListener('click', recStopCamera);
  }
  if (speakBtn)   speakBtn.addEventListener('click', () => recSpeak());
  if (stopSpkBtn) stopSpkBtn.addEventListener('click', recStopSpeak);
  if (clearBtn)   clearBtn.addEventListener('click', recClearText);
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initRecognitionSection);
} else {
  initRecognitionSection();
}
