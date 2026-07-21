# PDF & Image Compressor

A small tool to compress PDFs and images below a target size (default **500 KB**) —
handy for government / official portals that reject larger uploads. It reads a
folder of files and writes same-named, compressed copies to an output folder.

It comes in three flavors that share the same engine:

- **CLI** — `cli.py`
- **Desktop GUI** — `gui.py` (tkinter)
- **Web GUI** — `server.py` + `web/index.html` (FastAPI backend + no-build React frontend)

## How it works

- **Images** (`.jpg`, `.jpeg`, `.png`, `.bmp`, `.tiff`, `.webp`): re-encoded as
  JPEG with progressively lower quality, then downscaled if needed, until under
  the target. Photos stay in color.
- **PDFs** (`.pdf`): a two-tier strategy.
  1. **Ghostscript downsampling** — keeps real (vector) text sharp. Best for
     normal documents.
  2. **Rasterize + rebuild** — for scanned / image-heavy PDFs. Pages are
     rendered to images and reassembled into a JPEG-compressed PDF, searching
     **DPI → grayscale → JPEG quality** and measuring the real output size at
     each step, so it actually lands under the target while staying legible.
- Files already under the target are copied unchanged.

## Requirements

- Python 3.8+
- [Pillow](https://python-pillow.org/): `pip install -r requirements.txt`
- **Ghostscript** (system dependency, for PDFs):
  - macOS: `brew install ghostscript`
  - Ubuntu/Debian: `sudo apt install ghostscript`
  - Windows: https://www.ghostscript.com/releases/gsdnld.html
- tkinter (for the GUI) ships with most Python installs
  (Linux: `sudo apt install python3-tk`).

## Quality profiles

Both the CLI (`--quality`) and GUI (dropdown) expose three presets:

| Profile          | Priority                          | Behavior                                   |
| ---------------- | --------------------------------- | ------------------------------------------ |
| `max`            | Max legibility                    | Higher DPI, keeps color, high quality floor |
| `balanced`       | Balanced (default)                | Sensible middle ground                     |
| `smallest`       | Smallest file                     | Low DPI, grayscale early, low quality floor |

## CLI usage

```bash
# Compress everything in "original files" -> "compressed files" (500 KB, balanced)
python cli.py

# Custom input/output, 200 KB target, smallest-file profile
python cli.py "original files" -o "compressed files" -t 200 --quality smallest

# Just predict achievable sizes without writing anything (fast)
python cli.py --estimate
```

Options:

- `input_dir` — folder to process (default `original files`)
- `-o, --output` — output folder (default `compressed files`)
- `-t, --target` — target size in KB (default `500`)
- `-q, --quality` — `max` | `balanced` | `smallest` (default `balanced`)
- `--estimate` — predict sizes only; do not write output files
- `--enhance` / `--no-enhance` — contrast boost for faded scans (default: on)

## GUI usage

```bash
python gui.py
```

- Pick the **input** and **output** folders.
- Choose a **size preset** (500 KB … 20 KB, or **Custom** to type your own target)
  and a **quality** profile.
- **Enhance contrast** is on by default — when a PDF must be rasterized (Tier 2),
  pages get an ink-restore curve so faded scans stay readable after JPEG
  compression (uncheck / `--no-enhance` to disable).
- Click **Estimate sizes** for a fast prediction of the compressed size of each
  file (nothing is written), or **Compress** to run for real.
- Progress and a per-file results table (current → estimated/final size, %
  saved, status) update live; long work runs on a background thread.

## Web GUI usage

A lightweight browser UI: a small FastAPI backend serves a single-file React app
(loaded from a CDN — no `npm install` or build step). You drag-and-drop files,
pick a profile/target, then estimate or compress and download the results.

```bash
pip install -r requirements.txt   # installs fastapi, uvicorn, python-multipart
python server.py                  # then open http://127.0.0.1:8000
```

- **Estimate sizes** runs the fast predictive pass (nothing is written).
- **Compress** processes the uploaded files and returns a download link per file,
  plus a **Download all** button that zips every result into `compressed_files.zip`.
- Endpoints: `POST /api/estimate`, `POST /api/compress`, `GET /api/download/{token}`,
  `POST /api/download-all`.

## Files

- `compressor.py` — shared compression engine (profiles, image/PDF compression, estimator)
- `cli.py` — command-line interface
- `gui.py` — tkinter desktop app
- `server.py` — FastAPI backend for the web GUI
- `web/index.html` — no-build React frontend (loaded via CDN)
- `requirements.txt` — Python dependencies + system notes
