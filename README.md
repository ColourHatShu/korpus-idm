# Korpus IDM — Modern Dark IDM

A fast Internet Download Manager clone featuring a **Modern Dark / Fluent** PySide6 desktop interface, a **Dynamic File Segmentation** async engine, **Multi-Connection YouTube / HLS / DASH / FFmpeg** Video Grabber, **Site Grabber** spider, **Queue Scheduler**, **Speed Limiter**, **Drop Target**, and a **Manifest V3 Chrome/Edge Integration Extension** connected via **Chromium Native Messaging**.

## Project Structure

- `idm_clone/`
  - `engine.py` — Dynamic file segmentation, work-stealing byte range splitter, pause/resume, HTTP Range probing, retry recovery, and atomic segment merge.
  - `media_engine.py` — HLS (`.m3u8` + AES-128), DASH (`.mpd` video+audio muxing), FFmpeg integration, JS-less/cookie-resilient `yt-dlp` extraction, and 8-connection parallel HTTP chunk acceleration.
  - `grabber.py` — Async 4-step Site Grabber web spider with depth, domain, extension, and regex filters.
  - `scheduler.py` — Queue concurrency manager, timed scheduler, and post-completion actions.
  - `speed_limiter.py` — Real-time token-bucket global & per-file bandwidth throttler.
  - `storage.py` — Thread-safe SQLite WAL persistence.
  - `ipc.py`, `native_host.py`, `install_native_host.py` — Authenticated loopback IPC + Windows Chrome/Edge Native Messaging host.
  - `ui/` — PySide6 Modern Dark/Light Fluent desktop interface (`MainWindow`, `DownloadProgressDialog` with `SegmentedProgressBar` & sparkline, `DownloadFileInfoDialog`, `BatchDownloadDialog`, `OptionsDialog`, `SchedulerDialog`, `SiteGrabberDialog`, `DropTargetWidget`, `AppTrayIcon`).
- `extension/` — Manifest V3 browser extension (`service-worker.js`, Shadow DOM `video-grabber.js`, `popup`, `options`, generated PNG icons, deterministic manifest `"key"`).
- `tests/` — Automated pytest QA suite covering engine, media muxing, site grabber, scheduler, IPC, Native Messaging subprocess E2E, MV3 extension checks, and PySide6 UI.

## Windows Setup Installer

A standalone compiled Windows Setup Wizard is built at:

- `C:\Code\IDM-Clone\dist\KorpusIDM-Setup-1.0.1.exe`

To rebuild the installer from source (`PyInstaller` + `Inno Setup 6`):

```powershell
Set-Location C:\Code\IDM-Clone
.\.venv\Scripts\python.exe installer\build_setup.py
```

The installer deploys standalone `NexusDM.exe`, `NexusDMHost.exe`, `ffmpeg.exe`, and the `extension\` folder, registers Chrome/Edge Native Messaging automatically, creates Start Menu / Desktop shortcuts and a Windows Uninstaller, and opens the guided **Browser Extension Setup** dialog to load the extension into Chrome/Edge.

## Launching from Source

Double-click `run_idm.bat` or run:

```powershell
C:\Code\IDM-Clone\.venv\Scripts\python.exe C:\Code\IDM-Clone\run_idm.py
```

## Installing the Browser Extension (Chrome / Edge)

1. Register the Native Messaging host (already automated, or re-run anytime):
   ```powershell
   C:\Code\IDM-Clone\.venv\Scripts\python.exe -m idm_clone.install_native_host
   ```
   *(Or click **Install / Repair Native Messaging Host** inside **Options → General** in the desktop app.)*
2. Open `chrome://extensions` (or `edge://extensions`).
3. Enable **Developer mode**.
4. Click **Load unpacked** and select `C:\Code\IDM-Clone\extension`.
5. Thanks to the bundled manifest `"key"`, the extension ID is fixed (`miaeebncpmdfelengfkecdmnojdbllif`) and connects to Korpus IDM immediately.

## Running the QA Test Suite

```powershell
Set-Location C:\Code\IDM-Clone
.\.venv\Scripts\python.exe -m pytest -v
```
