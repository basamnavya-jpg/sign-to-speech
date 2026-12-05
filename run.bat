@echo off
setlocal

echo ============================================================
echo  Sign-to-Speech  ^|  ISL Recognition Backend
echo ============================================================

:: ── 1. Locate Python ────────────────────────────────────────────
set PYTHON=.\.venv\Scripts\python.exe

if not exist "%PYTHON%" (
    echo [setup] .venv not found. Creating virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo [error] Failed to create .venv. Is Python 3.12 on PATH?
        pause & exit /b 1
    )
    echo [setup] Installing dependencies from requirements.txt...
    .\.venv\Scripts\pip install -r requirements.txt --quiet
    if errorlevel 1 (
        echo [error] pip install failed.
        pause & exit /b 1
    )
    echo [setup] Environment ready.
)

:: ── 2. Verify the model checkpoint exists ───────────────────────
set CKPT=models\checkpoints\best_model.pt
if not exist "%CKPT%" (
    echo [error] Model checkpoint not found: %CKPT%
    echo         Run the project setup or restore the checkpoint.
    pause & exit /b 1
)
echo [ok]  Checkpoint: %CKPT%

:: ── 3. Open the browser after a short delay ─────────────────────
echo [info] Opening http://127.0.0.1:8000/ in 3 seconds...
start "" cmd /c "timeout /t 3 /nobreak >nul & start http://127.0.0.1:8000/"

:: ── 4. Start the server ─────────────────────────────────────────
echo [start] uvicorn main:app --host 127.0.0.1 --port 8000
"%PYTHON%" -m uvicorn main:app --host 127.0.0.1 --port 8000

pause
endlocal
