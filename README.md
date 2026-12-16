# YouTube Creator Finder & Channel Analyzer

Desktop application and CLI toolkit powered by the **YouTube Data API v3** and **Flet (Material 3)** for creator discovery, channel analytics, contact discovery, and full per-video metric exports.

---

## Features

- **Discover by Keywords (`main.py` / GUI):** Search YouTube by keyword across multiple languages and countries, filter by subscriber range and niche keywords, and rank creators by Long-Form performance.
- **Audit Specific Channels (`analyze_target_creators.py` / GUI):** Paste `@handles`, channel URLs, `UC...` IDs, Markdown links, or spreadsheet/Modash rows (or load a `.txt` file). Computes separated All vs. Long-Form view benchmarks, upload frequency, sponsorships, and best-effort contact discovery (channel bio, video descriptions, public `/about` outbound links, and public website pages).
- **Extract Channel Videos (`extract_channel_videos.py` / GUI):** Paste channel URLs or handles to export **all uploaded videos** into one combined Excel-ready CSV with exact columns:
  - `Channel Name`, `Video Title`, `Video URL`, `Published Date`, `Views`, `Likes`, `Comments`, `Duration`
- **Live Quota Tracking & Multi-Key Cycling:** Persistent per-key daily quota meter (`0 / 10,000` units, auto-resets at midnight Pacific Time), Windows Credential Manager storage via `keyring`, and optional automatic cycling across saved API keys when a key reaches its daily quota.
- **Resumable & Error-Safe Runs:** Pause anytime with **Stop & Save** (or automatically on quota exhaustion / error) to save partial CSV results, checkpoints, and detailed `_error.log` files so runs can resume cleanly without losing progress.
- **Optional GitHub Auto-Updater (`app_updater.py`):** Standalone `.exe` builds check GitHub Releases on launch (and via **Check Updates**) with non-forced options: **Update & Restart**, **Not Now**, or **Skip This Version**.

---

## Download & Run (Windows `.exe` — Non-Technical Users)

1. Download the latest `YouTubeCreatorFinder.exe` from the [Releases](https://github.com/Aditya7210/YouTube-Scrapper/releases) page.
2. Double-click `YouTubeCreatorFinder.exe` to launch the desktop app.
3. Add a **YouTube Data API v3 Key** under **1. API Key Profile** (saved securely in Windows Credential Manager) or toggle a one-time key.
4. Pick a mode (**Discover by Keywords**, **Audit Specific Channels**, or **Extract Channel Videos**), choose an output folder and new filename, and click **Start Extraction**.
5. When a newer GitHub Release is published, the app offers an optional update dialog so existing users can update in one click.

---

## Run From Source (Developers)

Requires **Python 3.12+** (or Python 3.10+).

```bash
pip install -r requirements.txt
python gui_app.py
```

### CLI Tools

- **Keyword discovery:**
  ```bash
  python main.py --queries "mini split review" --country US --languages en --output-dir output --output-name hvac_discovery
  ```
- **Audit specific channels:**
  ```bash
  python analyze_target_creators.py --channels @VansWorld @theresatrickforthat --no-filters --enrich-contacts --output-dir output --output-name target_audit
  ```
- **Extract all videos + views + duration into one combined CSV:**
  ```bash
  python extract_channel_videos.py --channels https://www.youtube.com/@VansWorld/ https://www.youtube.com/@theresatrickforthat/ --output-dir output --output-name channel_videos
  ```

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

---

## Building & Publishing Releases

GitHub Actions ([.github/workflows/release.yml](.github/workflows/release.yml)) automatically runs unit tests, builds `YouTubeCreatorFinder.exe` on `windows-latest` using [YouTubeCreatorFinder.spec](YouTubeCreatorFinder.spec), generates `YouTubeCreatorFinder.exe.sha256`, and publishes a GitHub Release whenever:
1. `APP_VERSION` in [version.py](version.py) is updated and pushed to `main`, **or**
2. A `v*` tag (e.g. `v2.3.0`) is pushed, **or**
3. **Actions -> Build & Publish Windows Release -> Run workflow** is triggered manually.

To build the `.exe` locally on Windows:

```bash
pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --clean YouTubeCreatorFinder.spec
```

---

## Security & Privacy

- No YouTube Data API keys are hardcoded in the repository.
- Saved keys are stored in the OS credential vault via `keyring` (`ApiKeyStore`), with only non-secret profile metadata and SHA-256 key fingerprints stored locally.
- Exported CSVs sanitize cells starting with formula prefixes (`=`, `+`, `-`, `@`, `\t`, `\r`) to prevent spreadsheet formula injection and never overwrite existing output files.
