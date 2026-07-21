"""Core compression logic for PDFs and images.

Compresses files to fit under a target size (default 500KB), a common
requirement for government / official document uploads.

Images are handled with Pillow, PDFs with Ghostscript (a system dependency).
A `QualityProfile` parameterizes the search so a single preset ("Max legibility",
"Balanced", "Smallest file") drives behavior across both images and PDFs.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Callable, List, Optional

try:
    from PIL import Image, ImageEnhance, ImageOps
except ImportError:  # pragma: no cover
    Image = None  # type: ignore
    ImageEnhance = None  # type: ignore
    ImageOps = None  # type: ignore

DEFAULT_TARGET_KB = 500
DEFAULT_ENHANCE_CONTRAST = True

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif", ".webp"}
PDF_EXTS = {".pdf"}
SUPPORTED_EXTS = IMAGE_EXTS | PDF_EXTS

# Ordered size presets surfaced in the UIs (Custom is handled by the caller).
SIZE_PRESETS = {
    "500 KB": 500,
    "200 KB": 200,
    "100 KB": 100,
    "50 KB": 50,
    "20 KB": 20,
}

# Minimum image dimension (px) we will downscale to before giving up.
_MIN_IMAGE_DIM = 200


def _kb(num_bytes: int) -> float:
    return num_bytes / 1024.0


# --------------------------------------------------------------------------- #
# Quality profiles
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QualityProfile:
    """Tunes the compression search for a legibility/size trade-off."""

    key: str
    label: str
    # PDF Tier 2 rasterize DPI steps (high -> low) and the lowest allowed DPI.
    pdf_dpi_steps: tuple = (200, 150, 120, 100, 85, 72, 60)
    pdf_dpi_floor: int = 72
    # In Tier 2, color pages are tried down to color_quality_floor; below that we
    # switch to grayscale, tried down to gray_quality_floor.
    color_quality_floor: int = 40
    gray_quality_floor: int = 25
    # If True, grayscale is attempted before deep color-quality drops.
    prefer_grayscale: bool = False
    # JPEG quality steps for image compression (high -> low).
    jpeg_qualities: tuple = (90, 85, 80, 75, 70, 60, 50, 40, 30, 25, 20)
    image_min_dim: int = _MIN_IMAGE_DIM

    def dpi_steps_capped(self) -> List[int]:
        return [d for d in self.pdf_dpi_steps if d >= self.pdf_dpi_floor] or [
            self.pdf_dpi_floor
        ]


MAX_LEGIBILITY = QualityProfile(
    key="max",
    label="Max legibility",
    pdf_dpi_steps=(300, 250, 200, 150, 120, 100),
    pdf_dpi_floor=100,
    color_quality_floor=55,
    gray_quality_floor=45,
    prefer_grayscale=False,
    jpeg_qualities=(95, 90, 85, 80, 75, 70, 60, 55),
    image_min_dim=400,
)

BALANCED = QualityProfile(
    key="balanced",
    label="Balanced",
    pdf_dpi_steps=(200, 150, 120, 100, 85, 72),
    pdf_dpi_floor=72,
    color_quality_floor=40,
    gray_quality_floor=25,
    prefer_grayscale=False,
    jpeg_qualities=(90, 85, 80, 75, 70, 60, 50, 40, 30, 25, 20),
    image_min_dim=_MIN_IMAGE_DIM,
)

SMALLEST = QualityProfile(
    key="smallest",
    label="Smallest file",
    pdf_dpi_steps=(150, 120, 100, 85, 72, 60),
    pdf_dpi_floor=60,
    color_quality_floor=30,
    gray_quality_floor=15,
    prefer_grayscale=True,
    jpeg_qualities=(75, 65, 55, 45, 35, 25, 20, 15),
    image_min_dim=150,
)

PROFILES = {p.key: p for p in (MAX_LEGIBILITY, BALANCED, SMALLEST)}
DEFAULT_PROFILE = BALANCED


def get_profile(profile: "QualityProfile | str | None") -> QualityProfile:
    """Normalize a profile key or object into a QualityProfile."""
    if profile is None:
        return DEFAULT_PROFILE
    if isinstance(profile, QualityProfile):
        return profile
    return PROFILES.get(str(profile).lower(), DEFAULT_PROFILE)


# --------------------------------------------------------------------------- #
# Result records
# --------------------------------------------------------------------------- #
@dataclass
class CompressionResult:
    name: str
    src_path: str
    dst_path: str
    original_kb: float
    new_kb: float
    target_kb: float
    status: str  # "copied", "compressed", "over_target", "skipped", "error"
    message: str = ""

    @property
    def under_target(self) -> bool:
        return self.new_kb <= self.target_kb

    @property
    def percent_saved(self) -> float:
        if self.original_kb <= 0:
            return 0.0
        return (1 - (self.new_kb / self.original_kb)) * 100.0


@dataclass
class EstimateResult:
    name: str
    src_path: str
    current_kb: float
    estimated_kb: float
    target_kb: float
    will_meet_target: bool
    status: str = "estimated"  # "estimated", "already_ok", "skipped", "error"
    message: str = ""

    @property
    def percent_saved(self) -> float:
        if self.current_kb <= 0:
            return 0.0
        return (1 - (self.estimated_kb / self.current_kb)) * 100.0


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _find_ghostscript() -> Optional[str]:
    """Return a usable Ghostscript executable name, or None if not found."""
    for candidate in ("gs", "gswin64c", "gswin32c"):
        if shutil.which(candidate):
            return candidate
    return None


def _encode_jpeg(img, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()


def _write_bytes(dst: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    with open(dst, "wb") as fh:
        fh.write(data)


def _prepare_rgb(img):
    """Flatten transparency / palette onto white and return an RGB image."""
    if img.mode in ("RGBA", "LA", "P"):
        background = Image.new("RGB", img.size, (255, 255, 255))
        converted = img.convert("RGBA")
        background.paste(converted, mask=converted.split()[-1])
        return background
    return img.convert("RGB")


def _enhance_legibility(img, *, strength: str = "document"):
    """Boost legibility so compressed scans don't look washed out.

    `strength`:
      - "document" — crush faded gray ink toward black and muddy paper toward
        white, then a mild contrast bump (Tier 2 rasterized PDF pages)
      - "photo" — mild contrast only (passport photos / signatures)
    """
    if ImageEnhance is None:
        return img

    if strength == "photo":
        return ImageEnhance.Contrast(img).enhance(1.12)

    # High black point: typical faded scan ink sits around ~150–170 and must
    # be pulled near-black. Flattening paper to white also helps JPEG size.
    black, white = 130, 220
    span = float(white - black)

    def _lut(x: int) -> int:
        if x <= black:
            return 0
        if x >= white:
            return 255
        return int((x - black) * 255 / span)

    remapped = img.point(_lut)
    return ImageEnhance.Contrast(remapped).enhance(1.25)


# --------------------------------------------------------------------------- #
# Image compression
# --------------------------------------------------------------------------- #
def compress_image(
    src: str,
    dst: str,
    target_kb: float = DEFAULT_TARGET_KB,
    profile: "QualityProfile | str | None" = None,
    enhance_contrast: bool = DEFAULT_ENHANCE_CONTRAST,
) -> float:
    """Compress an image to under target_kb, returning the resulting size in KB.

    Progressively lowers JPEG quality, then downscales dimensions, until the
    file is under target or the floor is reached. The best (smallest) result is
    always written to dst. Photos are kept in color.
    """
    if Image is None:
        raise RuntimeError("Pillow is not installed. Run: pip install Pillow")

    prof = get_profile(profile)
    target_bytes = int(target_kb * 1024)

    with Image.open(src) as img:
        img.load()
        work = _prepare_rgb(img)
        if enhance_contrast:
            work = _enhance_legibility(work, strength="photo")

        best_bytes: Optional[bytes] = None
        current = work
        while True:
            for quality in prof.jpeg_qualities:
                data = _encode_jpeg(current, quality)
                if best_bytes is None or len(data) < len(best_bytes):
                    best_bytes = data
                if len(data) <= target_bytes:
                    _write_bytes(dst, data)
                    return _kb(len(data))

            new_w = int(current.width * 0.85)
            new_h = int(current.height * 0.85)
            if new_w < prof.image_min_dim or new_h < prof.image_min_dim:
                break
            current = current.resize((new_w, new_h), Image.LANCZOS)

    assert best_bytes is not None
    _write_bytes(dst, best_bytes)
    return _kb(len(best_bytes))


# --------------------------------------------------------------------------- #
# PDF compression
# --------------------------------------------------------------------------- #
def _gs_downsample(gs: str, src: str, out: str, dpi: int) -> None:
    """Tier 1: Ghostscript pdfwrite downsampling (keeps vector text)."""
    preset = "/ebook" if dpi >= 120 else "/screen"
    cmd = [
        gs,
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.4",
        f"-dPDFSETTINGS={preset}",
        "-dNOPAUSE",
        "-dQUIET",
        "-dBATCH",
        "-dDetectDuplicateImages=true",
        "-dDownsampleColorImages=true",
        "-dDownsampleGrayImages=true",
        "-dDownsampleMonoImages=true",
        f"-dColorImageResolution={dpi}",
        f"-dGrayImageResolution={dpi}",
        f"-dMonoImageResolution={max(dpi, 72)}",
        f"-sOutputFile={out}",
        src,
    ]
    _run_gs(cmd)


def _run_gs(cmd: List[str]) -> None:
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except subprocess.CalledProcessError as exc:  # pragma: no cover
        raise RuntimeError(
            f"Ghostscript failed: {exc.stderr.decode(errors='replace')[:400]}"
        ) from exc


def _gs_rasterize(gs: str, src: str, dpi: int, workdir: str) -> List[str]:
    """Render each PDF page to a PNG at the given DPI. Returns page file paths."""
    pattern = os.path.join(workdir, "page-%04d.png")
    cmd = [
        gs,
        "-sDEVICE=png16m",
        "-dNOPAUSE",
        "-dQUIET",
        "-dBATCH",
        f"-r{dpi}",
        f"-sOutputFile={pattern}",
        src,
    ]
    _run_gs(cmd)
    pages = sorted(
        os.path.join(workdir, f)
        for f in os.listdir(workdir)
        if f.startswith("page-") and f.endswith(".png")
    )
    return pages


def _build_pdf_bytes(page_images, quality: int) -> bytes:
    """Assemble a list of PIL images into a JPEG-compressed PDF (in memory).

    Pillow encodes L/RGB pages with DCTDecode (JPEG) and honors `quality`.
    """
    buf = io.BytesIO()
    first, rest = page_images[0], page_images[1:]
    first.save(
        buf,
        format="PDF",
        save_all=True,
        append_images=rest,
        quality=quality,
        optimize=True,
    )
    return buf.getvalue()


def _tier2_search(
    gs: str,
    src: str,
    target_bytes: int,
    prof: QualityProfile,
    single_pass: bool = False,
    enhance_contrast: bool = DEFAULT_ENHANCE_CONTRAST,
) -> Optional[bytes]:
    """Tier 2: rasterize + rebuild, searching DPI / grayscale / JPEG quality.

    Returns the best PDF bytes found (smallest that fits, else overall smallest).
    If single_pass is True, only the floor DPI + one aggressive setting is tried
    (used by the fast estimator).
    """
    dpi_steps = prof.dpi_steps_capped()
    if single_pass:
        dpi_steps = [prof.pdf_dpi_floor]

    best: Optional[bytes] = None

    for dpi in dpi_steps:
        with tempfile.TemporaryDirectory(prefix="pdfcomp_") as workdir:
            page_paths = _gs_rasterize(gs, src, dpi, workdir)
            if not page_paths:
                continue

            color_pages = []
            for p in page_paths:
                with Image.open(p) as im:
                    page = _prepare_rgb(im).copy()
                    if enhance_contrast:
                        page = _enhance_legibility(page, strength="document")
                    color_pages.append(page)

            gray_pages = None

            def try_variant(pages, quality) -> Optional[bytes]:
                nonlocal best
                data = _build_pdf_bytes(pages, quality)
                if best is None or len(data) < len(best):
                    best = data
                if len(data) <= target_bytes:
                    return data
                return None

            if single_pass:
                gray_pages = [p.convert("L") for p in color_pages]
                got = try_variant(gray_pages, prof.gray_quality_floor)
                if got is not None:
                    return got
                continue

            # Color qualities (high -> down to color floor).
            color_qs = [q for q in prof.jpeg_qualities if q >= prof.color_quality_floor]
            gray_qs = [q for q in prof.jpeg_qualities if q >= prof.gray_quality_floor]

            if prof.prefer_grayscale:
                gray_pages = [p.convert("L") for p in color_pages]
                for q in gray_qs:
                    got = try_variant(gray_pages, q)
                    if got is not None:
                        return got
                for q in color_qs:
                    got = try_variant(color_pages, q)
                    if got is not None:
                        return got
            else:
                for q in color_qs:
                    got = try_variant(color_pages, q)
                    if got is not None:
                        return got
                gray_pages = [p.convert("L") for p in color_pages]
                for q in gray_qs:
                    got = try_variant(gray_pages, q)
                    if got is not None:
                        return got

    return best


def compress_pdf(
    src: str,
    dst: str,
    target_kb: float = DEFAULT_TARGET_KB,
    profile: "QualityProfile | str | None" = None,
    enhance_contrast: bool = DEFAULT_ENHANCE_CONTRAST,
) -> float:
    """Compress a PDF to under target_kb, returning the resulting size in KB.

    Tier 1 uses Ghostscript pdfwrite downsampling (keeps vector text sharp).
    Tier 2 rasterizes pages and rebuilds a JPEG-compressed PDF, searching
    DPI / grayscale / quality until it fits. When enhance_contrast is on,
    Tier 2 pages get an ink-restore curve after rasterize (Tier order is
    always 1 then 2 so vector text stays sharp when possible).
    """
    if Image is None:
        raise RuntimeError("Pillow is not installed. Run: pip install Pillow")
    gs = _find_ghostscript()
    if gs is None:
        raise RuntimeError(
            "Ghostscript not found. Install it (e.g. 'brew install ghostscript')."
        )

    prof = get_profile(profile)
    target_bytes = int(target_kb * 1024)
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)

    best_size: Optional[int] = None
    tmp = dst + ".tmp"

    def _try_tier2() -> Optional[int]:
        nonlocal best_size
        tier2 = _tier2_search(
            gs, src, target_bytes, prof, enhance_contrast=enhance_contrast
        )
        if tier2 is not None and (best_size is None or len(tier2) < best_size):
            _write_bytes(dst, tier2)
            best_size = len(tier2)
        return best_size

    def _try_tier1() -> Optional[int]:
        nonlocal best_size
        for dpi in prof.dpi_steps_capped():
            _gs_downsample(gs, src, tmp, dpi)
            size = os.path.getsize(tmp)
            if best_size is None or size < best_size:
                os.replace(tmp, dst)
                best_size = size
            elif os.path.exists(tmp):
                os.remove(tmp)
            if size <= target_bytes:
                break
        if os.path.exists(tmp):
            os.remove(tmp)
        return best_size

    _try_tier1()
    if best_size is not None and best_size <= target_bytes:
        return _kb(best_size)
    _try_tier2()

    assert best_size is not None
    return _kb(best_size)


# --------------------------------------------------------------------------- #
# Dispatch + folder helpers
# --------------------------------------------------------------------------- #
def compress_file(
    src: str,
    dst: str,
    target_kb: float = DEFAULT_TARGET_KB,
    profile: "QualityProfile | str | None" = None,
    enhance_contrast: bool = DEFAULT_ENHANCE_CONTRAST,
) -> CompressionResult:
    """Compress a single file (image or PDF), dispatching by extension.

    Files already at/under the target are copied unchanged.
    """
    name = os.path.basename(src)
    ext = os.path.splitext(src)[1].lower()
    original_bytes = os.path.getsize(src)
    original_kb = _kb(original_bytes)
    target_bytes = int(target_kb * 1024)

    if ext not in SUPPORTED_EXTS:
        return CompressionResult(
            name, src, dst, original_kb, original_kb, target_kb,
            status="skipped", message="unsupported file type",
        )

    if original_bytes <= target_bytes:
        os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
        shutil.copy2(src, dst)
        return CompressionResult(
            name, src, dst, original_kb, original_kb, target_kb,
            status="copied", message="already under target",
        )

    try:
        if ext in PDF_EXTS:
            new_kb = compress_pdf(src, dst, target_kb, profile, enhance_contrast)
        else:
            new_kb = compress_image(src, dst, target_kb, profile, enhance_contrast)
    except Exception as exc:  # noqa: BLE001
        return CompressionResult(
            name, src, dst, original_kb, original_kb, target_kb,
            status="error", message=str(exc),
        )

    status = "compressed" if new_kb <= target_kb else "over_target"
    message = "" if new_kb <= target_kb else "could not reach target; smallest kept"
    return CompressionResult(
        name, src, dst, original_kb, new_kb, target_kb,
        status=status, message=message,
    )


def _supported_entries(in_dir: str) -> List[str]:
    if not os.path.isdir(in_dir):
        raise NotADirectoryError(f"Input folder not found: {in_dir}")
    return sorted(
        f for f in os.listdir(in_dir)
        if os.path.isfile(os.path.join(in_dir, f))
        and os.path.splitext(f)[1].lower() in SUPPORTED_EXTS
    )


def compress_folder(
    in_dir: str,
    out_dir: str,
    target_kb: float = DEFAULT_TARGET_KB,
    profile: "QualityProfile | str | None" = None,
    progress_cb: Optional[Callable[[int, int, CompressionResult], None]] = None,
    enhance_contrast: bool = DEFAULT_ENHANCE_CONTRAST,
) -> List[CompressionResult]:
    """Compress every supported file in in_dir, writing to out_dir.

    Output files keep their original names. Optional progress_cb is called after
    each file as progress_cb(index, total, result).
    """
    entries = _supported_entries(in_dir)
    os.makedirs(out_dir, exist_ok=True)

    total = len(entries)
    results: List[CompressionResult] = []
    for i, fname in enumerate(entries, start=1):
        src = os.path.join(in_dir, fname)
        dst = os.path.join(out_dir, fname)
        result = compress_file(src, dst, target_kb, profile, enhance_contrast)
        results.append(result)
        if progress_cb is not None:
            progress_cb(i, total, result)

    return results


# --------------------------------------------------------------------------- #
# Predictive size estimator (fast, no output written)
# --------------------------------------------------------------------------- #
def estimate_file(
    src: str,
    target_kb: float = DEFAULT_TARGET_KB,
    profile: "QualityProfile | str | None" = None,
    enhance_contrast: bool = DEFAULT_ENHANCE_CONTRAST,
) -> EstimateResult:
    """Predict achievable compressed size with ONE fast low-fidelity pass.

    This is a quick predictor (roughly a lower bound of the final size), much
    faster than the full search. No output file is written.
    """
    name = os.path.basename(src)
    ext = os.path.splitext(src)[1].lower()
    current_bytes = os.path.getsize(src)
    current_kb = _kb(current_bytes)
    target_bytes = int(target_kb * 1024)
    prof = get_profile(profile)

    if ext not in SUPPORTED_EXTS:
        return EstimateResult(
            name, src, current_kb, current_kb, target_kb,
            will_meet_target=False, status="skipped",
            message="unsupported file type",
        )

    if current_bytes <= target_bytes:
        return EstimateResult(
            name, src, current_kb, current_kb, target_kb,
            will_meet_target=True, status="already_ok",
            message="already under target",
        )

    try:
        if ext in PDF_EXTS:
            est_bytes = _estimate_pdf_bytes(src, target_bytes, prof, enhance_contrast)
        else:
            est_bytes = _estimate_image_bytes(src, target_bytes, prof, enhance_contrast)
    except Exception as exc:  # noqa: BLE001
        return EstimateResult(
            name, src, current_kb, current_kb, target_kb,
            will_meet_target=False, status="error", message=str(exc),
        )

    est_kb = _kb(est_bytes)
    return EstimateResult(
        name, src, current_kb, est_kb, target_kb,
        will_meet_target=est_bytes <= target_bytes,
    )


def _estimate_image_bytes(
    src: str,
    target_bytes: int,
    prof: QualityProfile,
    enhance_contrast: bool = DEFAULT_ENHANCE_CONTRAST,
) -> int:
    if Image is None:
        raise RuntimeError("Pillow is not installed. Run: pip install Pillow")
    with Image.open(src) as img:
        img.load()
        work = _prepare_rgb(img)
        if enhance_contrast:
            work = _enhance_legibility(work, strength="photo")
    # One encode at a representative low quality; one downscale if still large.
    q = prof.jpeg_qualities[-1]
    data = _encode_jpeg(work, q)
    if len(data) > target_bytes:
        new_w = max(int(work.width * 0.7), prof.image_min_dim)
        new_h = max(int(work.height * 0.7), prof.image_min_dim)
        if (new_w, new_h) != work.size:
            data = _encode_jpeg(work.resize((new_w, new_h), Image.LANCZOS), q)
    return len(data)


def _estimate_pdf_bytes(
    src: str,
    target_bytes: int,
    prof: QualityProfile,
    enhance_contrast: bool = DEFAULT_ENHANCE_CONTRAST,
) -> int:
    gs = _find_ghostscript()
    if gs is None:
        raise RuntimeError(
            "Ghostscript not found. Install it (e.g. 'brew install ghostscript')."
        )
    # One aggressive Tier-2 pass at the floor DPI in grayscale.
    data = _tier2_search(
        gs, src, target_bytes, prof, single_pass=True, enhance_contrast=enhance_contrast
    )
    if data is None:
        # Fall back to a single Tier-1 pass at the floor DPI.
        with tempfile.TemporaryDirectory(prefix="pdfest_") as workdir:
            out = os.path.join(workdir, "est.pdf")
            _gs_downsample(gs, src, out, prof.pdf_dpi_floor)
            return os.path.getsize(out)
    return len(data)


def estimate_folder(
    in_dir: str,
    target_kb: float = DEFAULT_TARGET_KB,
    profile: "QualityProfile | str | None" = None,
    progress_cb: Optional[Callable[[int, int, EstimateResult], None]] = None,
    enhance_contrast: bool = DEFAULT_ENHANCE_CONTRAST,
) -> List[EstimateResult]:
    """Estimate achievable sizes for every supported file in in_dir."""
    entries = _supported_entries(in_dir)
    total = len(entries)
    results: List[EstimateResult] = []
    for i, fname in enumerate(entries, start=1):
        src = os.path.join(in_dir, fname)
        result = estimate_file(src, target_kb, profile, enhance_contrast)
        results.append(result)
        if progress_cb is not None:
            progress_cb(i, total, result)
    return results
