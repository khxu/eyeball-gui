# Eyeball GUI

A local drag-and-drop interface for [Eyeball](https://github.com/dvelton/eyeball), the Copilot CLI plugin that creates document analyses with highlighted source screenshots.

## Setup

Prerequisites:

- GitHub Copilot CLI installed and authenticated
- [`uv`](https://docs.astral.sh/uv/) installed
- Microsoft Word or LibreOffice for Word/RTF input

```bash
uv sync
uv run playwright install chromium
uv run eyeball-gui
```

Open <http://127.0.0.1:8000>, drop in a PDF, Word document, or RTF file, describe what you want analyzed, and download the generated Word report.

Python dependencies and commands are managed through `uv`. Uploaded documents and generated reports remain in the local `runs/` directory and are not sent anywhere except to the authenticated Copilot CLI process required to perform the analysis.

The backend builds reports with the upstream Eyeball screenshot utility and verifies the DOCX package before enabling download. Quote-only reports, unmatched anchors, and analysis sections without inline screenshots are rejected.

PDF text-layer mismatches are repaired against exact extracted lines before rendering. If no reliable highlight can be recovered, Eyeball includes the complete cited page as a clearly labeled screenshot fallback so the analysis can still finish with visual source evidence.

## Upstream plugin

The upstream Eyeball plugin is vendored under `vendor/eyeball` at its current MIT-licensed version. Its license is included at `vendor/eyeball/LICENSE`.
