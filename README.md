# Stream Guardian

Real-time stream bitrate monitor with automatic OBS scene protection.  
Monitors **Oryx / SRS**, **MediaMTX**, **SRT Live Server** (and irl-srt-server),
**BELABOX cloud**, **nginx-rtmp**, **Node-Media-Server**, **Nimble Streamer**,
**RIST** or any JSON stats page, and protects your stream when bitrate drops.

[![Build Release](https://github.com/PoizenJam/Stream-Guardian/actions/workflows/release.yml/badge.svg)](https://github.com/PoizenJam/Stream-Guardian/actions/workflows/release.yml)

---

## Quick Install

From the [Releases page](https://github.com/PoizenJam/Stream-Guardian/releases), either:

- **Installer:** `StreamGuardian-X.Y.Z-Setup.exe`: per-user install (no admin prompt), Start menu shortcut, uninstaller. Windows SmartScreen may warn because the app isn't code-signed: choose *More info*, then *Run anyway*.
- **Portable:** `StreamGuardian-X.Y.Z-Windows.zip`: extract the `StreamGuardian` folder and run `StreamGuardian.exe` inside it (keep the `_internal` folder next to it).

Settings live in `%APPDATA%\StreamGuardian` either way. Upgrading from 1.x converts them automatically (see *Several streams* below).

---

## Features

### Several Streams
- Monitor **any number of streams at once** (e.g. two cameras on one MediaMTX server), each with its own ingest settings, thresholds and protection actions
- A shared **scene arbiter** keeps them from fighting over OBS: the most serious problem is shown (disconnect beats low bitrate), and your scene comes back only when every stream is healthy
- Dashboard stream picker with a coloured status chip per stream; log lines, tray messages, webhooks (`{stream}`), CSV files and session summaries are labelled per stream
- 1.x settings and presets are converted on first load into one stream named "Main"
- **Backup feeds**: mark another stream as a stream's backup (a second encoder or connection). While the main feed is down and the backup is healthy, OBS shows the backup's scene; if the backup drops too, the normal Disconnect action runs. The backup only monitors and never alerts on its own

### Core Monitoring
- **Real-time bitrate graph**: rolling plot with current bitrate, average overlay and threshold lines; low-bitrate and disconnected periods are shaded (rehearsals lighter)
- **Status at a glance**: the tray icon's dot (green, amber, red, grey when OBS isn't connected, pause bars when auto-switch is off), the window title and the status bar show the worst state across all streams
- **Configurable rolling average** over a user-specified window
- **Session statistics**: peak, lowest while live, average, drops, uptime
- **Session summary** in the Log tab on Reset and on quit: drops, time spent in low bitrate and disconnected, longest outage
- **SRT / RIST link quality**: packet loss and round-trip time on the dashboard where the server reports them (MediaMTX over SRT, Nimble, RIST; SRT Live Server and BELABOX give round-trip time), with optional limits for low-bitrate protection and a round-trip time that counts as disconnected

### Stream Protection (independently configurable per state)
- **Scene switching mode**: switch to a designated OBS scene on low bitrate or disconnect
- **Source visibility mode**: toggle specific source visibility within a scene instead of switching
- Each mode (low bitrate, disconnect) is independently configured: mix and match
- Automatic restoration when bitrate recovers (skipped if you changed scenes yourself during the outage)
- Actions that couldn't run (OBS disconnected, whitelisted scene) are retried automatically once possible
- **Per-scene targets**: use a different protection scene depending on the scene you're on (e.g. "Gaming" drops to "Gaming BRB")

### Stability & Reliability
- **Waits for the show**: until a stream first goes live it shows as "Waiting for stream" (no OBS action, alerts or drops), so the app can run before you go live; session stats start when the stream does
- **Grace period**: wait N seconds below threshold before triggering (avoids false positives)
- **Recovery delay**: require N seconds of stable bitrate before switching back
- **Cooldown timer**: minimum time between auto-switches (prevents rapid flipping); escalation to Disconnected is never delayed
- **Hysteresis**: the three above combine to create robust, jitter-free behavior

### Ingest Servers
- **Server templates** in Settings fill in the backend and usual address for each supported server
- **Oryx / SRS** and **MediaMTX** via their HTTP APIs (host, port, path)
- **SRT Live Server / irl-srt-server / BELABOX cloud**, **nginx-rtmp**, **Node-Media-Server**, **Nimble Streamer** and **RIST** via their stats pages; the stats URLs, stream IDs and keys are the same ones NOALBS uses
- **Generic**: any JSON page with a bitrate in kbps at a key path

### OBS Integration
- **Only while streaming** (optional): nothing is switched before you start streaming or after you stop, and stopping during an outage puts your scene back
- Connects via built-in **OBS WebSocket** (OBS 28+)
- **Custom transition override**: use a specific OBS transition (e.g., Fade) for auto-switches; your own transition is put back afterwards
- **Scene whitelist**: scenes exempt from auto-switching (e.g., "Starting Soon", "Ending")
- Auto-reconnect with configurable retry interval
- **Event-driven**: scene changes made in OBS are picked up instantly over an obs-websocket event connection (falls back to 1-second polling if events are unavailable)
- **OBS custom events**: every state change is broadcast as an obs-websocket `CustomEvent` (`{"source": "StreamGuardian", "event": "state_changed", "stream", "state", "previous", "test", "avg_kbps"}`) for Streamer.bot, Advanced Scene Switcher, browser sources
- **Recording chapters**: optional chapter marker in the OBS recording at each drop and recovery (OBS 30.2+, Hybrid MP4)
- **Stream overlay**: a local Browser Source page showing live state and bitrate (`http://127.0.0.1:8765/`, options `?stream=Name&hide_when_normal=1&show_bitrate=0&scale=1.5`)
- **Remote control**: Stream Deck buttons, Streamer.bot or a chat bot can turn auto-switch on/off and run tests by opening a URL (token required; see *Remote control* below)
- **Setup check**: on OBS connect, after settings changes, and on demand, every scene, source and transition in your settings is checked against OBS; problems show as a banner on the dashboard

### Notifications
- **Audio alerts**: customizable sound files per event (low bitrate, disconnect, recovery) with volume control and a Play button to preview each
- **Webhook notifications**: Discord, Slack, or custom webhook with customizable message templates per event
- Uses `{bitrate}` and `{stream}` placeholders in templates
- **Per-stream alerts**: each stream can have its own webhook messages and sounds (blank = shared)
- **Flood limit**: at most N webhook messages per 10 minutes (default 6); skipped alerts are counted in the next message
- Test button to verify webhook connectivity
- **Auto-switch reminder**: a tray notification when auto-switch has been off for 10 minutes (adjustable, or off)

### Operational
- **System tray mode**: minimize to tray for unobtrusive monitoring
- **Auto-switch hotkey**: a system-wide keyboard shortcut (press it in Settings to set it) that turns auto-switching on and off, even while OBS or a game has focus on Windows
- Auto-switching always starts **on** when the app launches
- Window size, position, last tab and selected stream are remembered
- **One auto-switch control**: the dashboard button, tray menu, hotkey and remote control share it; a red bar on the dashboard says when protection is paused
- **Always on top** mode
- **Rehearse**: Test Low / Test Disconnect buttons run your real protection actions on demand, so you can check your BRB setup before going live (no grace period or cooldown, sounds play, no webhooks, not counted in stats, ends after 2 minutes)
- **Responsive UI**: monitoring and OBS requests run on a background thread, so the window never freezes if OBS stalls
- **Single instance**: launching a second copy shows a warning and brings the running window forward instead
- **Start with Windows** (minimized to the tray) and **always start minimized** options
- **Update notice**: checks GitHub Releases at launch and from *Help > Check for Updates* (never downloads anything itself)
- **Log file**: everything in the Log tab is also written to `%APPDATA%\StreamGuardian\logs\streamguardian.log` (rolling, 5 x 1 MB); *Help > Open Log Folder*
- **Copy Diagnostics**: *Help > Copy Diagnostics* puts the version, settings (passwords, tokens and webhook URLs removed, your user folder hidden) and the recent log on the clipboard for sending to whoever is helping you
- **Getting started checklist** on the dashboard for new setups, with links to the right Settings page
- **Friendly connection errors**: plain explanations instead of raw error codes (hover for the original); click a connection status to open its settings
- **Error safety net**: an unexpected error is logged with its details and shown in a message; the app keeps running instead of closing mid-stream

### Configuration
- **Persistent settings** saved between sessions (JSON)
- **Unapplied changes**: Settings marks edits that aren't applied yet and asks before quitting with them
- **Threshold helper**: live and session numbers next to the thresholds, and a Suggest button after a minute of streaming
- **Config presets**: save, load, delete, import and export named presets; each shows its streams and save date; exported presets leave out passwords, tokens and webhook URLs
- **Light/Dark themes** matching OBS Studio design conventions

### Logging
- **CSV bitrate logging**: timestamp, bitrate, average, state for every sample, plus an event column (state changes, tests) and SRT packet loss / RTT when available; one file per stream, with an Open Folder button in Settings
- **Event log**: plain-language log with filters (problems, state changes, per stream), search, colours and export

---

## Requirements

- **Python 3.10+**
- **OBS Studio 28+** (built-in WebSocket server)
- An ingest server with an HTTP stats page: **Oryx / SRS**, **MediaMTX**, **SRT Live Server** (or irl-srt-server), **BELABOX cloud**, **nginx-rtmp** (stat module), **Node-Media-Server**, **Nimble Streamer**, **RIST** (librist receiver), or any JSON endpoint (generic mode)

### Python Dependencies

```
PyQt6>=6.5
pyqtgraph>=0.13
obsws-python>=1.7
requests>=2.28
numpy>=1.24
```

---

## Quick Start

### 1. Install

```bash
cd stream-guardian
pip install -r requirements.txt
```

### 2. Configure OBS WebSocket

In OBS Studio: **Tools > WebSocket Server Settings**, enable it, note the port (default 4455) and set a password if you like.

### 3. Run

```bash
python main.py
```

### 4. Configure in the Settings tab

1. **Ingest Server**: pick your server under Template, then check the address and stream name
2. **OBS Connection**: match your OBS WebSocket settings
3. **Thresholds**: set low bitrate and disconnect thresholds
4. **Low Bitrate Protection**: choose Scene Switch or Source Visibility Toggle, configure target
5. **Disconnect Protection**: same, independently configured
6. Click **Apply Settings**

---

## Protection Modes

Each protection state (low bitrate and disconnect) can be independently configured to use one of two modes:

### Scene Switch Mode (default)
Switches OBS to a designated scene (e.g., "Low Bitrate" or "Be Right Back"). Restores the original scene on recovery.

### Source Visibility Toggle Mode
Instead of switching scenes, toggles a specific source's visibility within a scene. For example:
- **Low bitrate**: Show a "Low Quality" overlay on your main scene
- **Disconnect**: Hide the camera source and show a "BRB" image

To configure: select the scene containing the source, click **Fetch Sources** to populate the dropdown, select the source, and choose the action (show or hide). The original visibility is saved and restored automatically on recovery.

---

## Building a Distributable Executable

```bash
# Windows
build.bat

# Linux / macOS
chmod +x build.sh && ./build.sh
```

Output: the `dist/StreamGuardian` folder

---

## Remote Control

Turn it on under *Settings > App > Local Web Server* ("Allow remote control"). A token is generated; every command must include it, so a web page open in your browser can't control Stream Guardian. The settings page shows ready-to-copy URLs. GET and POST both work, so Stream Deck's *Website* action (with "GET request in background") or a Streamer.bot *Fetch URL* sub-action can call them.

| URL | Does |
|---|---|
| `/api/status` | JSON: version, auto-switch on/off, each stream's state (no token needed) |
| `/api/autoswitch?state=on\|off\|toggle&token=T` | Turn auto-switching on, off, or flip it |
| `/api/test?kind=low\|disconnect\|end&stream=Name&token=T` | Start or end a rehearsal (stream optional: defaults to the first) |

The server listens on `127.0.0.1` only unless "Allow other computers on my network" is ticked.

## Architecture

```
stream-guardian/
|-- main.py                 # Entry point
|-- config_manager.py       # Persistent settings (v2: several streams), migration, presets
|-- scene_arbiter.py        # Shared scene switching/restoring across streams
|-- overlay_server.py       # Local Browser Source overlay (HTTP)
|-- updater.py              # GitHub Releases update notice
|-- autostart.py            # Start with Windows (HKCU Run entry)
|-- app_log.py              # Rolling log file, uncaught-error handlers
|-- diagnostics.py          # Copy Diagnostics report (secrets removed)
|-- setup_check.py          # Settings vs OBS scenes/sources/transitions
|-- ui_logic.py             # Status summary, error wording, checklist, threshold suggestions
|-- log_filter.py           # Log tab filters
|-- ingest_client.py        # Stats poller for every backend + SRT link stats (background thread)
|-- ingest_parsers.py       # Stats page parsers: SLS/BELABOX, nginx-rtmp, NMS, Nimble, RIST
|-- ingest_backends.py      # Backend list, Settings fields and server templates
|-- obs_client.py           # OBS WebSocket client (requests + events) + source visibility control
|-- bitrate_engine.py       # State machine, rehearsal mode, webhooks, CSV log, session summary (own thread)
|-- single_instance.py      # Blocks a second copy; brings the running window forward
|-- gui/
|   |-- main_window.py      # Main window, menus, tray, hotkey binding
|   |-- dashboard.py        # Real-time graph + stat cards + indicators
|   |-- settings_tab.py     # All config with protection mode widgets
|   |-- presets_tab.py      # Preset save/load/import/export
|   |-- log_tab.py          # Event log viewer
|   |-- global_hotkey.py    # System-wide auto-switch hotkey (RegisterHotKey on Windows)
|   `-- themes.py           # OBS-style dark/light themes
|-- tests/                  # Unit tests (python -m unittest discover -s tests)
|-- requirements.txt
|-- build.spec              # PyInstaller build config
|-- build.bat / build.sh    # Build scripts
|-- installer.iss           # Inno Setup installer (built by the release workflow)
```

### State Machine

```
                 +------------------------+
                 |         NORMAL         |
                 |  (live scene/source)   |
                 +---+----------------+---+
  avg < low thresh   |                |   avg < disconnect thresh
  (after grace)      v                v   (after grace)
             +-------------+   +----------------+
             | LOW BITRATE |-->|  DISCONNECTED  |
             +------+------+   +-------+--------+
  (after recovery)  |                  |  (after recovery)
                    v                  v
                 +------------------------+
                 |         NORMAL         |
                 |  (original restored)   |
                 +------------------------+
```

Each transition executes either a scene switch or source visibility toggle depending on the per-state mode configuration. When moving between LOW_BITRATE and DISCONNECTED, the previous state's action is undone before the new one is applied. Escalating from LOW_BITRATE to DISCONNECTED is immediate and is not held back by the cooldown.

---

## Key Settings

| Setting | Default | Description |
|---------|---------|-------------|
| Low Bitrate Threshold | 1000 kbps | Trigger low-bitrate protection below this |
| Disconnect Threshold | 100 kbps | Trigger disconnect protection below this |
| Averaging Window | 5 s | Rolling window for average calculation |
| Grace Period | 3 s | Seconds below threshold before triggering |
| Recovery Delay | 5 s | Stable seconds required before restoring |
| Wait for the stream to go live | On | No protection, alerts or drops before a stream's first publish |
| Cooldown | 10 s | Minimum seconds between any auto-actions |
| Auto-switch Hotkey | Ctrl+Shift+F12 | System-wide shortcut to turn auto-switching on and off |
| Auto-switch reminder | 10 min | Tray notification while auto-switch stays off (0 = never) |
| Read link stats | On | Show packet loss and RTT where the server reports them |
| Max Packet Loss | Off | Enter low-bitrate protection above this loss % (SRT, RIST) |
| Max Round-Trip Time | Off | Enter low-bitrate protection above this RTT (SRT, RIST) |
| Disconnected Above | Off | Treat the stream as disconnected above this RTT |
| Only while OBS is streaming | Off | Switch nothing before or after the show |
| Backup stream / scene | None | Show the backup feed's scene while this stream is down |
| OBS custom event | On | Broadcast a CustomEvent on each state change |
| Recording chapters | Off | Chapter marker per drop/recovery (OBS 30.2+, Hybrid MP4) |
| Overlay | Off, port 8765 | Local Browser Source page; LAN access off by default |
| Start with Windows | Off | Start minimized to the tray at sign-in |
| Check for updates | On | Notice only, at launch |

---

## Tips

- **Tune thresholds to your stream.** At 6000 kbps, try low=2000-3000 and disconnect=100-500.
- **Source visibility mode** is great if you want to keep your scene layout and just overlay a "low quality" banner or hide your camera feed.
- **Scene switch mode** is simpler and works best if you have dedicated "BRB" or "Technical Difficulties" scenes.
- **Mix modes**: use source toggle for low bitrate (subtle) and scene switch for disconnect (obvious).
- **Save presets** for different scenarios: "Local LAN", "Remote IRL", "Collab".
- **Webhook templates** support `{bitrate}` and `{stream}` placeholders.
- **Rehearse before you go live** with Test Low / Test Disconnect on the dashboard.
- **SRT limits**: watch the Link card on a good day first, then set Max Packet Loss a few points above your normal level.
- **Coming from NOALBS**: pick the matching template and paste the same stats URL and publisher / application / key you used there.

---

## Building from Source

```bash
git clone https://github.com/PoizenJam/Stream-Guardian.git
cd stream-guardian
pip install -r requirements.txt
pip install pyinstaller
pyinstaller build.spec --noconfirm
```

The app will be in `dist/StreamGuardian/` (`StreamGuardian.exe` plus its `_internal` folder).

## Release Process

Unit tests run on every push to `main` and on pull requests (Windows, Python 3.12 and 3.14). Releases are built and published automatically by GitHub Actions when a version tag is pushed. The workflow runs the tests, then produces an installer, a portable Windows EXE zip and a source zip, and creates a draft release for review.

1. Bump `APP_VERSION` in `config_manager.py` (e.g. `1.2.0` to `1.2.1`)
2. Commit and push the version bump
3. Tag the release:
   ```bash
   git tag v1.2.1
   git push origin v1.2.1
   ```
4. GitHub Actions will:
   - Build `StreamGuardian-1.2.1-Windows.zip` and `StreamGuardian-1.2.1-Setup.exe` on a Windows runner with the embedded icon
   - Package `StreamGuardian-1.2.1-Source.zip` with the source files
   - Create a **draft** GitHub Release with all three files attached and auto-generated release notes
5. Review the draft release on GitHub, edit notes if needed, and publish

---

## License

MIT
