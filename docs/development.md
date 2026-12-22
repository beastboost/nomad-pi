# Validation and development

```bash
python -m pip install -r requirements.txt pytest
ALLOW_INSECURE_DEFAULT=true python -m pytest tests/ -q
ALLOW_INSECURE_DEFAULT=true python scripts/playback-selftest.py --smoke-hls --smoke-abr
node --check app/static/js/plex-preview.js
node --check app/static/js/plex-library.js
bash -n scripts/enable-unified-upnp.sh
```

The GitHub workflow is retained for CI when runners are available.
Hardware validation requires the target board; synthetic tests do not
prove real-world video playback or DLNA interoperability. Tested separately:
A733 finite browser playback, Plex 4K HEVC to H.264/AAC via HLS.js, and
combined local/Plex UPnP browsing. Automatic gateway migration, quality
selection and progress synchronisation need further device validation.

## What is where

| Folder | What it is |
| --- | --- |
| `app/` | The server (FastAPI) and the web app it serves |
| `android/` | Nomad for Android phones (Kotlin) |
| `desktop-app/` | A desktop client (Python, PyQt6) |
| `firmware/nomad-display/` | "Now playing" display for a WT32-SC01 Plus (ESP32-S3) |
| `os-builder/` | Builds a ready-made Raspberry Pi image |
| `tools/NomadTransferTool/` | Windows tool for renaming and copying media (`tools/build-transfer-tool.bat`) |
| `scripts/` | Setup helpers and maintenance scripts |
| `tests/` | Test suite |

Nomad TV's built files and its update list are on the `nomad-tv-updates` branch, which the app checks for new versions. Do not delete it.
