#!/usr/bin/env python3
"""Lightweight FastAPI backend for the React web GUI.

Serves a single-file React app (web/index.html, no build step) and exposes an
upload-based API that reuses the shared compression engine in compressor.py:

    POST /api/estimate  -> NDJSON stream: predict sizes for uploaded files
    POST /api/compress  -> NDJSON stream: compress files, return download tokens
    GET  /api/download/{token} -> download a compressed file
    POST /api/download-all -> zip multiple tokens into one download

Run:
    python server.py            # http://127.0.0.1:8000
    uvicorn server:app --reload
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from compressor import (
    DEFAULT_ENHANCE_CONTRAST,
    DEFAULT_TARGET_KB,
    PROFILES,
    SIZE_PRESETS,
    compress_file,
    estimate_file,
    get_profile,
)

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = BASE_DIR / "web" / "index.html"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("pdfcomp")

app = FastAPI(title="PDF & Image Compressor")

# token -> {"path": str, "filename": str}. Compressed outputs live in temp dirs
# that persist for the process lifetime so they stay downloadable.
_DOWNLOADS: Dict[str, Dict[str, str]] = {}


def _parse_target(raw: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="target must be a number (KB)")
    if value <= 0:
        raise HTTPException(status_code=400, detail="target must be positive")
    return value


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    if not INDEX_HTML.exists():
        raise HTTPException(status_code=500, detail="web/index.html not found")
    return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))


@app.get("/api/config")
def config() -> JSONResponse:
    return JSONResponse(
        {
            "default_target_kb": DEFAULT_TARGET_KB,
            "default_enhance_contrast": DEFAULT_ENHANCE_CONTRAST,
            "size_presets": SIZE_PRESETS,
            "profiles": [{"key": p.key, "label": p.label} for p in PROFILES.values()],
        }
    )


def _parse_bool(raw: str, default: bool = True) -> bool:
    if raw is None or raw == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _ndjson(event: Dict[str, Any]) -> str:
    return json.dumps(event, ensure_ascii=False) + "\n"


def _estimate_payload(r) -> Dict[str, Any]:
    return {
        "name": r.name,
        "current_kb": round(r.current_kb, 1),
        "estimated_kb": round(r.estimated_kb, 1),
        "percent_saved": round(r.percent_saved, 1),
        "will_meet_target": r.will_meet_target,
        "status": r.status,
        "message": r.message,
    }


def _compress_payload(r, token: Optional[str]) -> Dict[str, Any]:
    return {
        "name": r.name,
        "original_kb": round(r.original_kb, 1),
        "new_kb": round(r.new_kb, 1),
        "percent_saved": round(r.percent_saved, 1),
        "under_target": r.under_target,
        "status": r.status,
        "message": r.message,
        "token": token,
    }


@app.post("/api/estimate")
async def api_estimate(
    files: List[UploadFile] = File(...),
    target: str = Form(str(DEFAULT_TARGET_KB)),
    quality: str = Form("balanced"),
    enhance_contrast: str = Form(str(DEFAULT_ENHANCE_CONTRAST).lower()),
) -> StreamingResponse:
    target_kb = _parse_target(target)
    profile = get_profile(quality)
    enhance = _parse_bool(enhance_contrast, DEFAULT_ENHANCE_CONTRAST)
    total = len(files)

    async def events() -> AsyncIterator[str]:
        log.info(
            "Estimate start: %d file(s), target=%.0f KB, profile=%s, enhance=%s",
            total, target_kb, profile.key, enhance,
        )
        yield _ndjson({
            "type": "start",
            "mode": "estimate",
            "total": total,
            "target_kb": target_kb,
            "profile": profile.label,
            "enhance_contrast": enhance,
        })

        results = []
        with tempfile.TemporaryDirectory(prefix="pdfcomp_est_") as workdir:
            for index, upload in enumerate(files, start=1):
                name = _safe_name(upload.filename)
                src = os.path.join(workdir, name)
                log.info("[%d/%d] Estimating %s ...", index, total, name)
                yield _ndjson({
                    "type": "file_start",
                    "index": index,
                    "total": total,
                    "name": name,
                })

                await _save_upload(upload, src)
                r = await asyncio.to_thread(
                    estimate_file, src, target_kb, profile, enhance
                )
                payload = _estimate_payload(r)
                results.append(payload)
                log.info(
                    "[%d/%d] %s -> ~%.1f KB (%s)",
                    index, total, name, r.estimated_kb, r.status,
                )
                yield _ndjson({
                    "type": "file_done",
                    "index": index,
                    "total": total,
                    "result": payload,
                })

        fits = sum(1 for r in results if r.get("will_meet_target"))
        log.info("Estimate done: %d/%d under target", fits, total)
        yield _ndjson({
            "type": "done",
            "mode": "estimate",
            "target_kb": target_kb,
            "profile": profile.label,
            "enhance_contrast": enhance,
            "results": results,
        })

    return StreamingResponse(events(), media_type="application/x-ndjson")


@app.post("/api/compress")
async def api_compress(
    files: List[UploadFile] = File(...),
    target: str = Form(str(DEFAULT_TARGET_KB)),
    quality: str = Form("balanced"),
    enhance_contrast: str = Form(str(DEFAULT_ENHANCE_CONTRAST).lower()),
) -> StreamingResponse:
    target_kb = _parse_target(target)
    profile = get_profile(quality)
    enhance = _parse_bool(enhance_contrast, DEFAULT_ENHANCE_CONTRAST)
    total = len(files)

    async def events() -> AsyncIterator[str]:
        log.info(
            "Compress start: %d file(s), target=%.0f KB, profile=%s, enhance=%s",
            total, target_kb, profile.key, enhance,
        )
        yield _ndjson({
            "type": "start",
            "mode": "compress",
            "total": total,
            "target_kb": target_kb,
            "profile": profile.label,
            "enhance_contrast": enhance,
        })

        results = []
        # Output dir persists so downloads keep working after the request returns.
        out_dir = tempfile.mkdtemp(prefix="pdfcomp_out_")
        with tempfile.TemporaryDirectory(prefix="pdfcomp_in_") as in_dir:
            for index, upload in enumerate(files, start=1):
                name = _safe_name(upload.filename)
                src = os.path.join(in_dir, name)
                dst = os.path.join(out_dir, name)
                log.info("[%d/%d] Compressing %s ...", index, total, name)
                yield _ndjson({
                    "type": "file_start",
                    "index": index,
                    "total": total,
                    "name": name,
                })

                await _save_upload(upload, src)
                r = await asyncio.to_thread(
                    compress_file, src, dst, target_kb, profile, enhance
                )

                token = None
                if r.status in ("compressed", "copied", "over_target") and os.path.exists(dst):
                    token = uuid.uuid4().hex
                    _DOWNLOADS[token] = {"path": dst, "filename": name}

                payload = _compress_payload(r, token)
                results.append(payload)
                log.info(
                    "[%d/%d] %s -> %.1f KB (%s)",
                    index, total, name, r.new_kb, r.status,
                )
                yield _ndjson({
                    "type": "file_done",
                    "index": index,
                    "total": total,
                    "result": payload,
                })

        fits = sum(1 for r in results if r.get("under_target"))
        log.info("Compress done: %d/%d under target", fits, total)
        yield _ndjson({
            "type": "done",
            "mode": "compress",
            "target_kb": target_kb,
            "profile": profile.label,
            "enhance_contrast": enhance,
            "results": results,
        })

    return StreamingResponse(events(), media_type="application/x-ndjson")


@app.get("/api/download/{token}")
def download(token: str) -> FileResponse:
    entry = _DOWNLOADS.get(token)
    if not entry or not os.path.exists(entry["path"]):
        raise HTTPException(status_code=404, detail="file not found or expired")
    return FileResponse(
        entry["path"], filename=entry["filename"], media_type="application/octet-stream"
    )


class DownloadAllRequest(BaseModel):
    tokens: List[str]


@app.post("/api/download-all")
def download_all(body: DownloadAllRequest) -> FileResponse:
    """Zip all requested download tokens into a single archive."""
    if not body.tokens:
        raise HTTPException(status_code=400, detail="no tokens provided")

    entries = []
    seen_names: Dict[str, int] = {}
    for token in body.tokens:
        entry = _DOWNLOADS.get(token)
        if not entry or not os.path.exists(entry["path"]):
            raise HTTPException(status_code=404, detail=f"file not found or expired: {token}")
        name = entry["filename"]
        # Avoid zip name collisions if two uploads shared a basename.
        if name in seen_names:
            seen_names[name] += 1
            stem, ext = os.path.splitext(name)
            name = f"{stem}_{seen_names[name]}{ext}"
        else:
            seen_names[name] = 0
        entries.append((entry["path"], name))

    # Persist the zip so FileResponse can stream it after this handler returns.
    fd, zip_path = tempfile.mkstemp(prefix="pdfcomp_all_", suffix=".zip")
    os.close(fd)
    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path, name in entries:
                zf.write(path, arcname=name)
    except Exception:
        if os.path.exists(zip_path):
            os.remove(zip_path)
        raise

    zip_token = uuid.uuid4().hex
    _DOWNLOADS[zip_token] = {"path": zip_path, "filename": "compressed_files.zip"}
    return FileResponse(
        zip_path,
        filename="compressed_files.zip",
        media_type="application/zip",
    )


def _safe_name(filename: str | None) -> str:
    """Strip any path components from an uploaded filename."""
    base = os.path.basename(filename or "file")
    return base or "file"


async def _save_upload(upload: UploadFile, dst: str) -> None:
    with open(dst, "wb") as fh:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            fh.write(chunk)
    await upload.close()


if __name__ == "__main__":
    import uvicorn

    print("Serving PDF & Image Compressor at http://127.0.0.1:8000")
    uvicorn.run(app, host="127.0.0.1", port=8000)
