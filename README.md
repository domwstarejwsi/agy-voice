# Antigravity Voice PWA (`agy-voice`)

A zero-dependency, voice-first Progressive Web App (PWA) designed for Android Chrome in car mode, built on top of the local Google Antigravity CLI (`agy`).

## Features

* **Google Material 3 Dark UI**: High-contrast tonal dark surfaces designed for low glare during night driving, pill-shaped filter chips, inline SVG Material icons, selectable message text with one-tap copy buttons (per message and per code block), and a built-in zero-dependency XSS-safe Markdown renderer (headings, lists, code blocks, tables, links).
* **One-Tap Driving & Text Controls**:
  * When **Voice Mode** (`TRYB GŁOSOWY`) is enabled: giant primary action button that switches M3 tonal container by state:
    * Blue (`MÓW`) — idle / start listening
    * Red (`WYŚLIJ`) — listening / send immediately
    * Amber (`STOP`) — agent working / cancel run
    * Emerald (`PRZERWIJ I MÓW`) — speaking reply / interrupt and talk
  * When **Voice Mode** is disabled: the `MÓW` button is replaced on the main screen by a compact auto-growing text input with a side-by-side `WYŚLIJ` button (switching to a compact `STOP` bar while an agent run is active).
* **Two-Button Mode Controls** (persisted in `localStorage`):
  * `TRYB GŁOSOWY` (split pill: one-tap toggle + options sheet): groups all voice-control settings under one control:
    * `Czytaj`: Reads answers aloud via `speechSynthesis` (`pl-PL`, chunked at 210 characters for Android Chrome reliability, markdown/code stripped).
    * `Rozmowa`: Hands-free follow-up listening after each response completes (with Bluetooth A2DP→HFP settle delay, audio cues, and a 10 s no-speech timeout that cleanly closes the mic even in noisy car cabins).
    * `Auto`: Auto-sends recognized speech after 4 s of silence (preserving transcript across Android Chrome recognition restarts).
  * `KRÓTKO`: Second primary toggle next to Voice Mode; appends a concise Polish voice-mode prompt instruction when enabled (`Zwięzłe` vs `Pełne`).
* **Screen Wake Lock & Audio Cues**: Keeps the phone screen awake while visible and plays subtle `AudioContext` tones over car Bluetooth.
* **Model Switcher**: Compact model pill in the status bar opens a full-screen picker backed by `GET /api/models` (cached 1 h from `agy models` with background startup warmup) and persists the chosen model in `localStorage`.
* **Automatic Frontend Reload**: Server exposes a live `frontend_version` token (`index.html` mtime + size) in `/api/health` and SSE `done` events. When a new UI version is deployed, the PWA shows an `ODŚWIEŻ` banner and automatically reloads once idle (never interrupting active listening, streaming, or TTS playback).
* **Web/Mobile Remote Control Sync Guard**: Detects conversations currently held open in RAM by `antigravity-cli-daemon.service` (`agy remote-control serve`), prevents conflicting concurrent SQLite writes (`HTTP 409 DAEMON_CONFLICT`), and provides a safe one-tap `SYNC` action (`POST /api/sync-daemon`) when idle.

## Requirements

* Linux host running Python 3.11+ (stdlib only — no third-party Python packages required).
* Authenticated [Antigravity CLI (`agy`)](https://antigravity.google/) installed on the host.
* HTTPS reverse proxy or tunnel (e.g. Cloudflare Tunnel + Cloudflare Access) for Android Chrome `SpeechRecognition` and `Wake Lock` permissions.

## Quick Start

```bash
git clone https://github.com/domwstarejwsi/agy-voice.git /opt/agy-voice
cd /path/to/your/workspace
python3 /opt/agy-voice/server.py
```

Open `http://<host>:8787` locally or expose it over HTTPS (recommended: Cloudflare Tunnel + Cloudflare Access with Google sign-in).

### Configuration (Environment Variables)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `AGY_VOICE_HOST` | `0.0.0.0` | Listen address |
| `AGY_VOICE_PORT` | `8787` | Listen port |
| `AGY_VOICE_WORKDIR` | Current working directory | Workspace directory passed to `agy` |
| `AGY_BIN` | `agy` from `PATH` or `~/.local/bin/agy` | Path to `agy` binary |
| `AGY_BRAIN_DIR` | `~/.gemini/antigravity-cli/brain` | Antigravity transcript/brain directory |
| `AGY_CONVERSATIONS_DIR` | `~/.gemini/antigravity-cli/conversations` | Antigravity SQLite conversation store |
| `AGY_DAEMON_UNIT` | `antigravity-cli-daemon.service` | User systemd unit for Remote Control daemon sync guard |
| `AGY_DAEMON_BUSY_WINDOW_SEC` | `20` | Activity window (seconds) to block daemon restarts during active turns |
| `AGY_VOICE_TOKEN` | *(empty)* | Optional bearer token (`Authorization: Bearer <token>` or `X-Agy-Token`); omit when behind Cloudflare Access |

### Running as a systemd Service

Copy and adapt [deploy/agy-voice.service.example](deploy/agy-voice.service.example):

```bash
sudo cp /opt/agy-voice/deploy/agy-voice.service.example /etc/systemd/system/agy-voice.service
# Edit WorkingDirectory and AGY_VOICE_WORKDIR
sudo systemctl daemon-reload
sudo systemctl enable --now agy-voice.service
```

## HTTP API

| Method & Path | Purpose |
| :--- | :--- |
| `GET /` | Car-Mode PWA (`static/index.html`) |
| `GET /api/health` | Service health, active run flag, `frontend_version`, and `antigravity-cli-daemon` status |
| `GET /api/models` | Cached list of available `agy models` (`?refresh=1` to force refresh) |
| `GET /api/conversations` | 25 most recent conversations with `daemon_open` status |
| `GET /api/conversations/<id>/history` | Last 20 user/assistant turns from `transcript.jsonl` |
| `POST /api/chat` | Streams SSE (`status`, `init`, `delta`, `done`, `cancelled`, `error`); returns `409` on daemon conflict |
| `POST /api/cancel` | Sends `SIGTERM` to the active `agy` subprocess group |
| `POST /api/sync-daemon` | Restarts `antigravity-cli-daemon.service` when idle so Web/Mobile reloads SQLite from disk |
