<div align="center">

# 🤖 J.A.R.V.I.S. (Holographic Windows AI Assistant)

**Ultra-Low Latency Python Voice Co-Pilot & Autonomous Desktop System with Holographic PyQt6 HUD and Multi-Model AI Routing**

Built with **Python 3.13**, **PyQt6 / QWebEngineView**, **Groq Whisper & Qwen**, **Google Gemini Multi-Model Router**, **Fish Audio PCM**, **SQLite**, and **Blender 5.3** — provides Administrator-elevated desktop automation, a live telemetry Command Deck and Compact Floating Orb HUD, sub-5ms local command routing, multi-account IMAP/SMTP email management, procedural 3D `.blend` generation, ordered major-task execution, and two-tier safety confirmations.

![Python](https://img.shields.io/badge/Python-3.11%2B-FF9900?style=for-the-badge&logo=python&logoColor=white)
![Desktop GUI](https://img.shields.io/badge/Desktop%20GUI-PyQt6%20HUD-00A8E8?style=for-the-badge&logo=qt&logoColor=white)
![AI Router](https://img.shields.io/badge/AI%20Router-Groq%20%2B%20Gemini-3B82F6?style=for-the-badge&logo=googlegemini&logoColor=white)
![Voice TTS](https://img.shields.io/badge/Voice%20TTS-Fish%20Audio%20PCM-00B37E?style=for-the-badge)

Developed by [Sagar Sengupta](https://github.com/Sagarsen2003)

</div>

---

## 🎬 Live Demo

![J.A.R.V.I.S. Holographic HUD Live Demo](docs/jarvis-demo.gif)

## 📸 Live Screenshots

| Full Command Deck (Standby & Telemetry) | Major Task Execution & Voice Waveform |
| :---: | :---: |
| ![J.A.R.V.I.S. Command Deck](docs/hud-deck.png) | ![J.A.R.V.I.S. Task Progress Deck](docs/hud-task-progress.png) |

| Two-Tier Safety Confirmation (`Yes or no?`) | Compact Floating Orb Mode |
| :---: | :---: |
| ![J.A.R.V.I.S. Safety Confirmation](docs/hud-safety.png) | ![J.A.R.V.I.S. Compact Floating Orb](docs/hud-orb.png) |

## 📁 Project Structure

- [main.py](main.py) — Main orchestrator (`FastRouter` integration, `jarvis.log` millisecond latency logging, Admin elevation, `--minimized` System Tray, `--no-admin`, `--test-hud`)
- [fast_router.py](fast_router.py) — Sub-5ms local command router (open/close apps, YouTube, volume/mute, brightness, screenshot/time/battery, sleep/wake) bypassing cloud LLM
- [hud_ui.py](hud_ui.py) & [ui/](ui/) — Borderless draggable PyQt6 `QWebEngineView` dashboard (Command Deck, Compact Floating Orb, hidden `nvidia-smi` telemetry, and freeze-to-tray sleep mode)
- [voice_engine.py](voice_engine.py) — Fish Audio PCM streaming, cached wake/ack clips, cancellable playback, first-audio callbacks, and bounded Edge-TTS fallback
- [listener.py](listener.py) — Ultra-fast mic listener (`pause_threshold=0.5`, `non_speaking_duration=0.35`, `phrase_limit=8.0`), Groq `whisper-large-v3-turbo` STT + 3s Google fallback
- [brain.py](brain.py) — Auto-routed Groq (`qwen/qwen3.8-27b`) + Gemini Smart Multi-Model Router (`gemini-3.5-flash-lite`, `gemini-3.6-flash`, `gemini-robotics-er-2-preview`), lean tool schemas, and `ThreadPoolExecutor` parallel tool calls + SQLite memory
- [advisor.py](advisor.py) — Background watcher populating HUD Next Best Action chips
- [safety.py](safety.py) — Two-tier safety confirmation for destructive/external/power/service operations
- [setup_admin_autostart.ps1](setup_admin_autostart.ps1) — Registers `Jarvis_System_Core` Windows Scheduled Task (`AtLogOn`, `RunLevel Highest`, `pythonw.exe main.py --minimized`)
- [tools/](tools/) — Full Windows system modules (`app_control`, `blender_3d`, `browser_web`, `desktop_automation`, `file_manager`, `system_hardware`, `terminal_executor`, `email_comms`, `memory_notes`)
- [command_runtime.py](command_runtime.py) — Bounded command queue, shared deadlines, and cancellation
- [process_runner.py](process_runner.py) — Windows Job containment and cleanup of timed-out process trees
- [task_profiles.py](task_profiles.py) & [task_engine.py](task_engine.py) — Major-task budgets, ordered plans, saved execution results, and progress tracking
- [model_routing.py](model_routing.py) — Model pools and quota-aware cooldowns for the conversation/task planner

## 🚀 Run on Your Own Machine

### Prerequisites

- **OS:** Windows 10 or Windows 11
- **Python:** Python 3.11+ (tested on Python 3.13)
- **Hardware:** Working microphone and audio output device
- **Optional:** [Blender](https://www.blender.org/download/) installed (auto-detected, or set `BLENDER_EXECUTABLE` in `.env`) for 3D `.blend` scene generation

### 1. Clone & Install Dependencies

Open PowerShell in your preferred workspace folder:

```powershell
git clone https://github.com/Sagarsen2003/JARVIS.git
cd JARVIS

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. Configure `.env`

Copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

Open `.env` and fill in your API keys:

| Variable | Purpose | Required? |
| :--- | :--- | :--- |
| `GROQ_API_KEY` | Ultra-fast LLM routing (`qwen/qwen3.8-27b`) + `whisper-large-v3-turbo` STT | Recommended (falls back to Gemini + Google Speech if blank) |
| `GEMINI_API_KEY` | Gemini Smart Multi-Model Router (`gemini-3.5-flash-lite` / `3.6-flash` / spatial & vision) | Recommended (configure at least `GROQ_API_KEY` or `GEMINI_API_KEY`) |
| `FISH_API_KEY` & `FISH_VOICE_ID` | Real-time Fish Audio PCM voice streaming | Optional (automatically falls back to `edge-tts` `en-GB-RyanNeural`) |
| `BLENDER_EXECUTABLE` | Custom path to `blender.exe` | Optional (auto-detected on Windows) |
| `EMAIL_ACCOUNTS` | JSON array for multi-account IMAP/SMTP reading & sending | Optional |

### 3. Launch J.A.R.V.I.S.

- **Standard interactive launch (with Administrator privileges via UAC prompt):**
  ```powershell
  .\launch_jarvis.bat
  ```
  *(Or run `.\.venv\Scripts\python.exe main.py` directly from PowerShell.)*

- **Launch without Administrator prompt (standard user mode):**
  ```powershell
  .\.venv\Scripts\python.exe main.py --no-admin
  ```

- **HUD visual check only (disables continuous mic standby loop):**
  ```powershell
  .\test_hud.bat
  ```

- **Silent Windows System Tray boot (runs in background listening for `"Wake up Jarvis"`):**
  ```powershell
  .\.venv\Scripts\pythonw.exe main.py --minimized
  ```

- **Optional: Auto-start elevated in System Tray at Windows logon:**
  ```powershell
  powershell.exe -ExecutionPolicy Bypass -File .\setup_admin_autostart.ps1
  ```
  *(Creates Windows Scheduled Task `Jarvis_System_Core` running `pythonw.exe main.py --minimized` at logon.)*

- **Verify your setup offline (mocked cloud APIs & temporary databases):**
  ```powershell
  .\.venv\Scripts\python.exe -B tests\run_offline.py
  ```

## 🎙️ How to Use J.A.R.V.I.S.

Once the HUD launches, you can speak directly (**Direct Voice** mode — no wake word needed) or type into the command deck input bar at the bottom:

- **HUD Controls:**
  - **TALK** — Interrupt active speech and immediately listen for one command.
  - **DIRECT VOICE / WAKE: JARVIS** — Switch between always-listening direct commands and requiring `"Jarvis"` / `"Hey Jarvis"`.
  - **MIC** — Mute or unmute continuous microphone capture.
  - **HALT** — Cancel active/queued commands and stop voice output.
  - **ORB MODE / DECK** — Toggle between the full telemetry Command Deck and the compact always-on-top Floating Orb.
  - **Close (`✕`) / `"Go to sleep"`** — Freezes the HUD into the Windows System Tray (`J` icon); say **"Wake up Jarvis"** or double-click the tray icon to restore.

- **Example Commands to Try:**
  - **Instant Local Fast-Path (`< 5 ms`):** *"Open Chrome"*, *"Close Notepad"*, *"Play synthwave mix on YouTube"*, *"Set volume to 40"*, *"Mute"*, *"Set brightness to 70"*, *"Take a screenshot"*, *"What time is it?"*, *"Check battery"*
  - **Desktop, Screen & Blender 3D:** *"Analyze what is on my screen"*, *"Find UI coordinates for the Save button"*, *"Create a glowing cyan spacecraft scene in Blender"*
  - **System, Files, Notes & Email:** *"Give me a system health brief"*, *"Organize my Downloads folder"*, *"Remember that my workspace is D:\\Projects"*, *"List my email accounts"*, *"Major task: inspect my script, fix bugs, and run tests"*

## Response time and controls

The normal launcher requests Windows Administrator access through UAC. If elevation is declined, it exits instead of silently running with standard privileges. `--no-admin` remains an explicit standard-user option. Elevated child processes verify their actual Windows token before starting. The startup log records `Access mode: ADMINISTRATOR` or `STANDARD`; `cache/runtime_status.json` records the running PID, project directory, privilege level, and lifecycle state for diagnostics. The AI receives the actual access level. Administrator mode does not remove the existing confirmations for destructive actions.

Commands enter a queue with room for three pending requests. Desktop actions execute in order, while speech runs separately. The microphone can accept another request during execution. Press **STOP**, or say **stop** while JARVIS is listening, to cancel active and queued work. Press **TALK** to interrupt playback and dictate; automatic capture still suppresses JARVIS's own speaker audio to avoid feedback. Spoken safety confirmations are handled even while an action is waiting for approval.

Polite requests such as “could you please open notepad” and simple CPU/RAM/GPU/system-status checks use local routing. App discovery is warmed in the background and cached for five minutes. The HUD draws at 15 FPS when idle and 30 FPS during audio, and thermal queries are cached for ten seconds.

Quick commands have 20 seconds of active execution, with 8 seconds per AI request and at most four successful response rounds across providers. Failed AI requests still consume wall-clock time but do not consume a successful response round. Queue waiting is measured separately; queued commands expire after five minutes. Timeouts and exhausted step limits report failure instead of saying “Done.” Existing configuration files automatically inherit the defaults listed in `.env.example`.

## Confirmations

Confirmations display and speak only **“Yes or no?”**, with **YES** and **NO** buttons. You can also say or type either answer. The action still waits for confirmation; a timeout cancels it. Detailed action descriptions remain in the local log.

## Email accounts

JARVIS can list configured accounts, check their connections, read unread messages, search messages, open a returned message by its UID and account, and send mail from a selected account. Reading and searching default to all accounts, with results labeled by account. They leave messages unread and use bounded parallel connections, so a failed account does not hide another account's results when those connections finish within the request budget. Message downloads are capped at 64 KiB; opened message text is capped at 8,000 characters. Attachments are not downloaded separately.

Use commands such as **“List my email accounts”**, **“Check unread email in all accounts”**, **“Search my work account for the meeting”**, or **“From my personal account, email alex@example.com with subject Meeting and message Can we meet tomorrow?”** Replace `work` and `personal` with your configured aliases. Sending requires a Yes/No confirmation. If several accounts are configured, specify the sender or set `DEFAULT_EMAIL_ACCOUNT`; JARVIS asks which account when neither is supplied. Connection checks only authenticate and never send a message. A successful send means the SMTP server accepted it; it does not confirm delivery to the recipient's inbox. Uncertain or partially accepted sends are reported without automatic resending.

Configure up to ten accounts in `EMAIL_ACCOUNTS` in `.env`, using the single-line JSON example in [.env.example](.env.example). Each account has a unique `alias`, `email`, and `password_env` referring to a local environment variable, or a `password` field. Existing `EMAIL_ADDRESS` / `EMAIL_PASSWORD` settings continue to work. Gmail server names are inferred; other providers need `imap_server` and `smtp_server`. IMAP uses TLS (normally port 993); SMTP uses TLS on port 465 or STARTTLS on port 587. Keep credentials in your local `.env`, not in chat or source control. Credential values are never included in tool results.

For Gmail password authentication, use a [Google App Password with 2-Step Verification](https://support.google.com/accounts/answer/185833), if your account supports it. Providers that require OAuth2 can use `auth: "oauth2"` and `access_token_env` (or `access_token`). Supply and refresh that token externally; this version does not include a browser sign-in or automatic token refresh. “Configured” means settings are present, not that sign-in has succeeded; ask **“Check my email connections”** to verify them.

## Automatic model switching

Set `BRAIN_PROVIDER=groq_only` to disable Gemini for the planner, screen tools, and Blender generation. Groq uses its model pool with one organization key. In Groq conversations, distinct tool steps may continue past the round threshold within the overall deadline and tool-call budget. Repeated batches at the threshold or an exhausted call budget trigger an answer from the available results with tools disabled. Gemini-only features require an alternative implementation in this mode.

The conversation/task planner tries another configured model when a model hits a rate limit, becomes unavailable, or returns an incompatible tool response. When that provider's candidates are exhausted, it switches between Groq and Gemini using the existing keys. There is no spoken interruption or need to repeat the command; the HUD ticker shows the switch. A failed request still adds latency, so zero delay cannot be guaranteed.

The default regular Gemini pool is `GEMINI_MODEL` → `GEMINI_FALLBACK_MODEL` → `gemini-3.1-flash-lite` → `gemini-3.8-flash`. Spatial requests put `GEMINI_SPATIAL_MODEL` first. The default Groq pool is `GROQ_MODEL` → `openai/gpt-oss-20b` → `openai/gpt-oss-120b`. Major-model overrides go first for major tasks. `BRAIN_PROVIDER` determines which provider is tried first; `auto` prefers Groq for ordinary text and Gemini for spatial work.

Customize additional candidates with comma-separated `GEMINI_FALLBACK_MODELS` and `GROQ_FALLBACK_MODELS` in `.env`. Blank values use the defaults. Only add text models that support function calling and are available to your account; image/video/music/TTS endpoints are not interchangeable task planners. Each list is deduplicated and limited to 12 additional models. No billing changes or new API keys are required to activate the fallback code.

Cooldowns honor `Retry-After`, Groq reset headers, and Gemini `RetryInfo`. Recognized Gemini daily limits wait until midnight Pacific; ordinary rate limits without a reset hint wait 60 seconds. Temporary server failures wait 30 seconds; inaccessible/missing models also get a cooldown. Invalid credentials skip the affected provider. Cooldowns persist across commands until they expire or JARVIS restarts. They do not increase quotas or bypass project/organization limits. See [Gemini limits](https://aistudio.google.com/docs/rate-limits) and [Groq limits](https://console.groq.com/docs/rate-limits).

Conversation history and observed tool results accompany a handoff. Quick commands keep an in-memory execution journal; major tasks also save progress to disk. A replacement model receives completed results instead of starting from scratch. Exact repeated mutations reuse recorded results, with default arguments normalized. If a mutation failed, was declined, or has an uncertain outcome, the handoff stops for inspection. Existing confirmations remain required. If all configured models are unavailable, JARVIS reports it and retains major-task progress; it does not automatically restart the job after a quota reset. Existing nested vision/Blender generation, speech recognition, and speech synthesis keep their own provider routes.

## Major tasks

Requests to build projects or Blender scenes, research reports, organize files, or perform multiple steps automatically select major-task mode. Use an explicit prefix when needed: **“Major task: inspect the files in C:\\Projects\\Demo, fix the failing script, then run its tests.”** Simple commands continue to use the quick route.

Major tasks get a five-minute execution budget, 30 seconds per AI request, up to 16 model rounds, 48 tool calls (including plan updates), and 4,096 output tokens per AI response. These are limits, not guaranteed completion times. Set `JARVIS_MAJOR_*` values in `.env` to adjust them. `GEMINI_MAJOR_MODEL` and `GROQ_MAJOR_MODEL` optionally select models available to your account; otherwise existing routes apply. Terminal calls may request up to 300 seconds and Blender builds up to 180 seconds, always limited by the remaining task budget.

JARVIS creates an ordered plan, executes each step, and records result evidence before marking it completed. The HUD shows an expandable progress list. Say **“task status”** or **“show progress”** to display progress immediately without joining the command queue or waiting for an AI request. **STOP** cancels the active task and pending commands. Existing safety confirmations still apply.

Actions that change files, desktop focus, or external services run in order. A failed action skips the rest of that batch so the model can inspect the failure. Only explicitly read-only tool batches run concurrently. If a provider fails, another provider may continue from recorded results only when no failed or uncertain mutation exists. Exact repeats of completed mutations reuse their saved result instead of executing again. This safeguard applies within one task; it cannot undo earlier actions or deduplicate differently worded actions or a newly submitted task.

Terminal commands can run again after a successful file write, so tests evaluate changed code instead of reusing an old result. File reads return at most 4,000 characters with a `next_start_char` offset; the AI can continue reading without loading the entire file into memory. In major mode, unavailable Blender generation reports a failure instead of substituting the generic demo scene; a complete `bpy_script` can still be supplied directly.

Plans and bounded tool results are stored locally in `jarvis_tasks.db` beside the memory database (override with `JARVIS_TASK_DB_PATH`). They survive restarts for status inspection; interrupted tasks do not automatically resume. The database can contain excerpts of files or emails read by tools. Raw tool arguments are represented by fingerprints. A task with unfinished steps is reported as incomplete even if the AI returns a final answer. Progress tracking records tool evidence; it does not guarantee that AI-generated code or reports are correct.

Terminal, app-discovery, service, connectivity, and Blender subprocesses use Windows Jobs. Timeouts and cancellation terminate their descendants too. Use `launch_app` for applications that should remain open; background children of terminal commands remain contained in their command's Job. Cancellation cannot undo actions already completed, and native device calls/file operations finish their current operation before reaching a cancellation checkpoint.

Fish Audio waits at most five seconds per network operation before falling back; Edge synthesis is bounded to ten seconds per segment. Cached replies avoid synthesis. Normal cloud conversations still incur speech-recognition, AI, and synthesis network time; local matching time is not the complete voice-response latency.

`jarvis.log` now retains time spent on failed AI attempts. It records capture, STT, queue, router, AI, tools, and actual wall time. `Total_to_speech` is emitted when the first audio chunk is written to the output stream; cancellation or failed speech records `n/a` rather than a stale first-byte value. OS audio buffering can add a small delay after this measurement.

The original integration tests in `test_jarvis_modules.py` also exercise real cloud TTS, hardware, and Blender. Run full discovery only when those integrations are configured and available.
