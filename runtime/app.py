from __future__ import annotations

import argparse
import gc
import filecmp
import functools
import hashlib
from concurrent.futures import ThreadPoolExecutor
import io
import ipaddress
import json
import math
import mimetypes
import os
import re
import subprocess
import sys
import shutil
from pathlib import Path
import tempfile
import time
import threading
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageChops, ImageCms, ImageOps

from media_engine import (
    MediaError,
    STEAM_LIMIT,
    _canvas_start_size,
    geometry_for as media_geometry_for,
    probe_media,
    find_best_loop,
    process_media,
    ffmpeg_exe,
    validate_media_options,
    tint_channels,
    tint_gif_file,
    _tint_filter,
    _fit_artwork_gifs,
    SQUARE_PIXEL_FILTER,
)

APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "web"
PROJECTS_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "SteamShowcaseToolkit" / "projects"
APP_VERSION = "1.3"
RELEASES_URL = "https://github.com/WitchAtaraxia/Steam-Showcase-Toolkit/releases"


def _release_version(value):
    if not isinstance(value, str) or not re.fullmatch(r"v?\d{1,6}(?:\.\d{1,6}){0,3}", value):
        return None
    parts = tuple(map(int, value.removeprefix("v").split(".")))
    return parts + (0,) * (4 - len(parts))


@functools.lru_cache(maxsize=1)
def check_for_update():
    """One bounded, anonymous check per running Toolkit process."""
    request = urllib.request.Request(
        "https://api.github.com/repos/WitchAtaraxia/Steam-Showcase-Toolkit/releases/latest",
        headers={"Accept": "application/vnd.github+json", "User-Agent": f"SteamShowcaseToolkit/{APP_VERSION}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            raw = response.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return {"update": None}
        release = json.loads(raw)
        if not isinstance(release, dict):
            return {"update": None}
        tag = release.get("tag_name")
        version = _release_version(tag)
        if version and version > _release_version(APP_VERSION) and not release.get("draft") and not release.get("prerelease"):
            return {"update": {"version": tag.removeprefix("v"), "url": RELEASES_URL + "/tag/" + tag}}
    except (OSError, ValueError):
        pass
    return {"update": None}


PROJECT_MAGIC = b"SSTCOLLAGE1\n"
PROJECT_FORMAT = "SteamShowcaseToolkit.CollageProject"
PROJECT_MAX_MANIFEST = 8 * 1024 * 1024
MAX_UPLOAD = 2 * 1024 * 1024 * 1024  # local streaming guard; avoids arbitrary 250 MiB ceiling for 4K clips
UPLOAD_CHUNK = 1024 * 1024
STATIC_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}

# Oversized animations are expensive for no visible Steam benefit. 1000 px is
# deliberately a soft working cap, not a forced final size: smaller sources are
# left alone and Guide mode only steps down further when the byte budget needs it.
LARGE_DIMENSION_TRIGGER = 1000
GUIDE_PREFERRED_HEIGHT = 275
OPTIMIZE_COLOR_FLOOR = 128
SHOWCASE_COLOR_FLOOR = 36
OPTIMIZE_MIN_SIDE = 64
GUIDE_SCALE_MIN = 0.90       # never drop more than 10% in one normal step
GUIDE_SCALE_MAX = 0.97       # but make at least a small, useful step
FRAME_PIXEL_BUDGET = 160_000_000  # ~480 MB raw RGB, before Pillow overhead
PALETTE_SAMPLE_FRAMES = 300


class CropError(RuntimeError):
    pass


def _windows_reserved_stem(name: str) -> bool:
    stem = (name or "").split(".", 1)[0].rstrip(" .").upper()
    return stem in {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }


def _loopback_host(value: str | None) -> bool:
    host = (value or "").strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _project_filename(name: str) -> str:
    """Return one Windows-safe, traversal-proof project filename while preserving Unicode."""
    raw = (name or "").strip()
    if raw.lower().endswith(".sstcollage"):
        raw = raw[:-11]
    forbidden = '<>:"/\\|?*'
    raw = "".join("_" if c in forbidden or ord(c) < 32 else c for c in raw)
    raw = " ".join(raw.split()).strip(" .")[:120] or "Collage"
    if _windows_reserved_stem(raw):
        raw = f"_{raw}"
    return f"{raw}.sstcollage"


def _project_path(name: str) -> Path:
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    return PROJECTS_DIR / _project_filename(name)


def _migrate_projects() -> None:
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    root = APP_DIR.parent
    if root.parent.name == "releases":
        root = root.parent.parent
    folders = [APP_DIR / "projects", root / "runtime" / "projects"]
    folders.extend(root.glob("releases/SteamShowcaseToolkit_*/runtime/projects"))
    ledger = PROJECTS_DIR / "migrated-projects.json"
    try:
        migrated = json.loads(ledger.read_text(encoding="utf-8"))
        if not isinstance(migrated, dict):
            migrated = {}
    except (OSError, ValueError):
        migrated = {}
    for folder in sorted(set(folders)):
        if folder.resolve() == PROJECTS_DIR.resolve():
            continue
        for source in sorted(folder.glob("*.sstcollage")):
            stat = source.stat()
            stamp = f"{stat.st_mtime_ns}:{stat.st_size}"
            key = str(source.resolve())
            if migrated.get(key) == stamp:
                continue
            try:
                _read_project_manifest(source)
            except (CropError, OSError) as exc:
                print(f"Skipped invalid old project {source.name}: {exc}")
                continue
            target = PROJECTS_DIR / source.name
            suffix = hashlib.sha256(key.encode()).hexdigest()[:8]
            number = 0
            while True:
                if target.exists() and filecmp.cmp(source, target, shallow=False):
                    break
                try:
                    destination = target.open("xb")
                except FileExistsError:
                    number += 1
                    target = PROJECTS_DIR / f"{source.stem} (import {suffix}-{number}).sstcollage"
                    continue
                try:
                    with destination, source.open("rb") as origin:
                        shutil.copyfileobj(origin, destination, UPLOAD_CHUNK)
                except Exception:
                    target.unlink(missing_ok=True)
                    raise
                break
            migrated[key] = stamp
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False, dir=PROJECTS_DIR) as temp:
        json.dump(migrated, temp)
    os.replace(temp.name, ledger)


def _gif_transform_requested(*, height=0, fit="cover", zoom=1, panx=0, pany=0,
                             start=0, end=0, fps=0, loop_blend=0) -> bool:
    validate_media_options(frame_height=height, zoom=zoom, panx=panx, pany=pany,
                           start=start, end=end, fps=fps, loop_blend=loop_blend)
    return fit != "cover" or any(abs(value - default) > 1e-9 for value, default in (
        (height, 0), (zoom, 1), (panx, 0), (pany, 0), (start, 0), (end, 0), (fps, 0), (loop_blend, 0)
    ))


def _read_project_manifest(path: Path) -> dict:
    """Validate the tiny container header/manifest without loading bundled media into RAM."""
    size = path.stat().st_size
    with path.open("rb") as fh:
        if fh.read(len(PROJECT_MAGIC)) != PROJECT_MAGIC:
            raise CropError("Not a Steam Showcase Toolkit collage project")
        raw_len = fh.read(4)
        if len(raw_len) != 4:
            raise CropError("Collage project header is truncated")
        manifest_len = int.from_bytes(raw_len, "little")
        if not 2 <= manifest_len <= PROJECT_MAX_MANIFEST:
            raise CropError("Collage project manifest is invalid")
        raw_manifest = fh.read(manifest_len)
        if len(raw_manifest) != manifest_len:
            raise CropError("Collage project manifest is truncated")
    try:
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CropError("Collage project manifest is invalid") from exc
    if not isinstance(manifest, dict):
        raise CropError("Collage project manifest is invalid")
    try:
        version = int(manifest.get("version") or 0)
    except (TypeError, ValueError):
        raise CropError("Unsupported collage project version") from None
    if manifest.get("format") != PROJECT_FORMAT or version not in {1, 2}:
        raise CropError("Unsupported collage project version")
    if version == 1:
        if not isinstance(manifest.get("state"), dict) or not isinstance(manifest["state"].get("sections"), list):
            raise CropError("Collage project layout is invalid")
    else:
        pages = manifest.get("pages")
        if not isinstance(pages, list) or not pages:
            raise CropError("Collage project pages are invalid")
        for page in pages:
            state = page.get("state") if isinstance(page, dict) else None
            if not isinstance(state, dict) or not isinstance(state.get("sections"), list):
                raise CropError("Collage project page layout is invalid")
            try:
                hold_cs = int(page.get("holdCs", 200))
            except (TypeError, ValueError):
                raise CropError("Collage project page timing is invalid") from None
            if not 10 <= hold_cs <= 6000:
                raise CropError("Collage project page timing is invalid")
    media = manifest.get("media")
    if not isinstance(media, list):
        raise CropError("Collage project media list is invalid")
    payload_size = 0
    try:
        for item in media:
            length = int(item["length"])
            if length < 0:
                raise ValueError
            payload_size += length
    except (TypeError, ValueError, KeyError):
        raise CropError("Collage project media list is invalid") from None
    if len(PROJECT_MAGIC) + 4 + manifest_len + payload_size != size:
        raise CropError("Collage project media payload is truncated or malformed")
    return manifest


def _safe_source_stem(source_name: str) -> str:
    stem = Path(source_name or "").stem.strip() or "steam_showcase"
    stem = "".join(c if c.isascii() and (c.isalnum() or c in " ._-()[]") else "_" for c in stem)
    stem = " ".join(stem.split()).strip(" ._")[:120] or "steam_showcase"
    return f"_{stem}" if _windows_reserved_stem(stem) else stem


def _download_zip_name(source_name: str, mode: str) -> str:
    """Use the source filename for browser/API downloads without unsafe header characters."""
    stem = _safe_source_stem(source_name)
    suffix = {
        "artwork": "artwork",
        "workshop": "workshop",
        "optimize": "optimized",
        "guide_long": "long_guide",
        "guide_square": "guide",
    }.get(mode, mode)
    return f"{stem}_{suffix}.zip"


def _save_export_folder(zip_data: bytes, source_name: str, mode: str) -> tuple[Path, bool]:
    root = APP_DIR.parent / "Exports"
    with zipfile.ZipFile(io.BytesIO(zip_data)) as archive:
        members = archive.infolist()
        names = [item.filename for item in members]
        if not 1 <= len(members) <= 5 or len(set(name.casefold() for name in names)) != len(names):
            raise CropError("Invalid export file list.")
        for item in members:
            name = item.filename
            if (not name or name in {".", ".."} or name != name.rstrip(" .")
                    or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name)
                    or _windows_reserved_stem(name)
                    or Path(name).suffix.lower() not in {".gif", ".png", ".jpg", ".jpeg", ".webp"}
                    or not 0 < item.file_size <= STEAM_LIMIT):
                raise CropError("Invalid export filename or file size.")
        files = [(item.filename, archive.read(item)) for item in members]
    folder = None
    try:
        root.mkdir(exist_ok=True)
        if root.resolve() != root.absolute():
            raise CropError("Exports must be a regular folder beside the tool.")
        prefix = f"{_safe_source_stem(source_name)[:24]}_{mode}_{time.strftime('%Y%m%d-%H%M%S')}_"
        folder = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
        for name, data in files:
            with (folder / name).open("xb") as output:
                output.write(data)
    except OSError as exc:
        if folder is not None and folder.resolve().parent == root.resolve():
            shutil.rmtree(folder, ignore_errors=True)
        raise CropError("Could not save beside the tool. Use a writable installation folder or choose Download ZIP instead.") from exc
    try:
        os.startfile(str(folder))
        opened = True
    except (AttributeError, OSError):
        opened = False
    return folder, opened


def _rename_optimize_output(zip_data: bytes, meta: dict, source_name: str) -> tuple[bytes, dict]:
    """Make Optimize's single output inherit the source name, not a mode name."""
    names = list(meta.get("output_names") or [])
    if len(names) != 1:
        return zip_data, meta
    ext = Path(names[0]).suffix or ".gif"
    name = f"{_safe_source_stem(source_name)}{ext}"
    with zipfile.ZipFile(io.BytesIO(zip_data), "r") as zf:
        members = zf.namelist()
        if len(members) != 1:
            return zip_data, meta
        data = zf.read(members[0])
    meta = dict(meta)
    meta["output_names"] = [name]
    return _zip_outputs([data], [name]), meta


COLLAGE_PAGES_MAGIC = b"SSTPAGESGIF1\n"
COLLAGE_PAGES_MAX_MANIFEST = 1024 * 1024
COLLAGE_PAGES_MAX = 64


def _fit_collage_gif(data: bytes, limit: int = STEAM_LIMIT) -> bytes:
    if len(data) <= limit:
        return data
    fitted = _fit_artwork_gifs([data], limit)
    if fitted:
        return fitted[0][0]
    raise CropError("This collage GIF exceeds 5 MiB. Reduce the canvas height, shorten the animation, or use fewer slideshow pages.")


def _make_video_preview(source: Path, output: Path) -> None:
    resize = "scale='max(2,min(960,iw))':'max(2,min(960,ih))':force_original_aspect_ratio=decrease:force_divisible_by=2"
    try:
        subprocess.run(
            [ffmpeg_exe(), "-nostdin", "-y", "-v", "error", "-i", str(source), "-map", "0:v:0", "-an",
             "-vf", f"{SQUARE_PIXEL_FILTER},{resize},setsar=1", "-c:v", "libx264",
             "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CropError("A compatible video preview could not be created. You can still export from the source.") from exc
    if not output.stat().st_size:
        raise CropError("The compatible video preview is empty.")


def _encode_collage_pages_gif(page_paths: list[Path], hold_cs: list[int], limit: int = STEAM_LIMIT) -> tuple[bytes, dict]:
    """Quantize still slideshow pages with FFmpeg, then package exact GIF delays with Pillow."""
    if not page_paths or len(page_paths) != len(hold_cs):
        raise CropError("Slideshow pages are invalid")
    if len(page_paths) > COLLAGE_PAGES_MAX:
        raise CropError(f"Slideshow is limited to {COLLAGE_PAGES_MAX} pages")

    try:
        ffmpeg = ffmpeg_exe()
    except MediaError as exc:
        raise CropError(str(exc)) from exc

    with tempfile.TemporaryDirectory(prefix="sst_pages_gif_") as td:
        work = Path(td)
        palettes: list[Path] = []
        size = None
        for i, page in enumerate(page_paths):
            try:
                with Image.open(page) as im:
                    current = (int(im.width), int(im.height))
            except Exception as exc:
                raise CropError(f"Could not decode slideshow page {i + 1}") from exc
            if current[0] <= 0 or current[1] <= 0:
                raise CropError("Slideshow page dimensions are invalid")
            if size is None:
                size = current
            elif current != size:
                raise CropError("Slideshow pages do not share the same canvas size")
            if not 10 <= int(hold_cs[i]) <= 6000:
                raise CropError("Slideshow page timing is invalid")
            palettes.append(work / f"palette_{i:03d}.png")

        def run_ffmpeg(cmd: list[str], noun: str):
            try:
                subprocess.run(cmd, check=True, capture_output=True, timeout=240)
            except subprocess.TimeoutExpired as exc:
                raise CropError(f"Could not {noun}: FFmpeg timed out") from exc
            except (OSError, subprocess.CalledProcessError) as exc:
                detail = getattr(exc, "stderr", b"")
                if isinstance(detail, bytes):
                    detail = detail.decode("utf-8", "replace")
                raise CropError(f"Could not {noun}: {str(detail).strip() or exc}") from exc

        workers = max(1, min(4, len(page_paths)))
        def make_palette(pair):
            page, palette = pair
            run_ffmpeg([
                ffmpeg, "-y", "-v", "error", "-i", str(page),
                "-vf", "palettegen=max_colors=256:stats_mode=full:reserve_transparent=0",
                str(palette),
            ], "build slideshow palette")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(make_palette, zip(page_paths, palettes)))

        def encode_strategy(label: str, paletteuse: str) -> bytes:
            quantized = [work / f"q_{label.replace(' ', '_')}_{i:03d}.png" for i in range(len(page_paths))]
            def quantize(args):
                page, palette, output = args
                run_ffmpeg([
                    ffmpeg, "-y", "-v", "error", "-i", str(page), "-i", str(palette),
                    "-lavfi", paletteuse, "-frames:v", "1", str(output),
                ], "quantize slideshow page")
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(quantize, zip(page_paths, palettes, quantized)))

            frames: list[Image.Image] = []
            try:
                for output in quantized:
                    with Image.open(output) as im:
                        frames.append(im.copy())
                out = io.BytesIO()
                frames[0].save(
                    out, format="GIF", save_all=True, append_images=frames[1:],
                    duration=[int(v) * 10 for v in hold_cs], loop=0, optimize=False,
                    disposal=1, include_color_table=True,
                )
                return out.getvalue()
            finally:
                for frame in frames:
                    frame.close()

        # First measure the smallest full-256 result. Dithered files are always
        # larger, so this gives us the real byte headroom before spending CPU.
        attempts: list[dict] = []
        baseline = encode_strategy("No_dither", "paletteuse=dither=none")
        attempts.append({"strategy": "No dither", "bytes": len(baseline)})
        if len(baseline) > limit:
            return baseline, {
                "width": size[0], "height": size[1], "pages": len(page_paths),
                "strategy": "No dither", "colors": 256, "bytes": len(baseline),
                "limit": limit, "over_limit": True, "attempts": attempts,
            }

        headroom = limit / max(1, len(baseline))
        # ponytail: these thresholds are deliberately coarse. They only choose
        # which already-tested FFmpeg dither to try first; an oversized probe
        # falls through to the next weaker mode. Upgrade to a predictor only if
        # real projects show this bounded 1-3 probe ladder becoming expensive.
        if headroom >= 1.18:
            strategies = [
                ("Floyd-Steinberg", "paletteuse=dither=floyd_steinberg"),
                ("Bayer 3", "paletteuse=dither=bayer:bayer_scale=3"),
                ("Bayer 4", "paletteuse=dither=bayer:bayer_scale=4"),
                ("Bayer 5", "paletteuse=dither=bayer:bayer_scale=5"),
            ]
        elif headroom >= 1.10:
            strategies = [
                ("Bayer 4", "paletteuse=dither=bayer:bayer_scale=4"),
                ("Bayer 5", "paletteuse=dither=bayer:bayer_scale=5"),
            ]
        elif headroom >= 1.04:
            strategies = [("Bayer 5", "paletteuse=dither=bayer:bayer_scale=5")]
        else:
            strategies = []

        for label, paletteuse in strategies:
            data = encode_strategy(label, paletteuse)
            attempts.append({"strategy": label, "bytes": len(data)})
            if len(data) <= limit:
                return data, {
                    "width": size[0], "height": size[1], "pages": len(page_paths),
                    "strategy": label, "colors": 256, "bytes": len(data),
                    "limit": limit, "over_limit": False, "attempts": attempts,
                }

        return baseline, {
            "width": size[0], "height": size[1], "pages": len(page_paths),
            "strategy": "No dither", "colors": 256, "bytes": len(baseline),
            "limit": limit, "over_limit": False, "attempts": attempts,
        }


def _probe_static_image(path: Path) -> dict:
    try:
        with Image.open(path) as im:
            if getattr(im, "n_frames", 1) > 1:
                raise CropError("Animated WebP/APNG is not supported here; convert it to GIF or video first.")
            im = ImageOps.exif_transpose(im)
            return {
                "width": int(im.width),
                "height": int(im.height),
                "fps": 0.0,
                "duration": 0.0,
                "codec": str(im.format or "image").lower(),
                "pix_fmt": im.mode,
                "color_matrix": None,
                "color_matrix_reason": "static RGB image",
                "static": True,
            }
    except CropError:
        raise
    except Exception as exc:
        raise CropError(f"Could not read image: {exc}") from exc


def _open_gif(path: Path) -> Image.Image:
    """Open ordinary GIFs and Toolkit outputs carrying Steam's trailer patch."""
    with path.open("rb") as source:
        source.seek(-1, os.SEEK_END)
        patched = source.read(1) == b"\x21"
    if not patched:
        return Image.open(path)
    data = path.read_bytes()
    return Image.open(io.BytesIO(data[:-1] + b"\x3b"))


def _normalized_static_image(source: Image.Image) -> Image.Image:
    """Apply EXIF orientation and convert an embedded source profile to sRGB pixels."""
    oriented = ImageOps.exif_transpose(source)
    try:
        icc = oriented.info.get("icc_profile")
        if icc:
            try:
                alpha = oriented.getchannel("A") if "A" in oriented.getbands() else None
                color = oriented.convert("RGB") if alpha is not None else oriented
                converted = ImageCms.profileToProfile(
                    color,
                    ImageCms.getOpenProfile(io.BytesIO(icc)),
                    ImageCms.createProfile("sRGB"),
                    outputMode="RGB",
                )
                if color is not oriented:
                    color.close()
                if alpha is not None:
                    converted.putalpha(alpha)
                    alpha.close()
                if converted.mode == "RGBA":
                    return converted
                result = converted.convert("RGBA")
                converted.close()
                return result
            except (ImageCms.PyCMSError, OSError, TypeError, ValueError):
                # Invalid third-party profiles should not make an otherwise
                # decodable local image unusable; Pillow's normal conversion is
                # the same safe fallback used for unprofiled files.
                pass
        return oriented.convert("RGBA")
    finally:
        oriented.close()


def _render_static_canvas(
    source: Image.Image,
    canvas: tuple[int, int],
    fit: str,
    zoom: float,
    pan_x: float,
    pan_y: float,
) -> Image.Image:
    """Apply the same simple framing policy as the browser/FFmpeg path."""
    cw, ch = canvas
    src = _normalized_static_image(source)
    sw, sh = src.size
    zoom = max(1.0, min(float(zoom), 4.0))
    px = min(1.0, max(0.0, (float(pan_x) + 1.0) / 2.0))
    py = min(1.0, max(0.0, (float(pan_y) + 1.0) / 2.0))

    if fit == "contain":
        scale = min(cw / sw, ch / sh)
        rw, rh = max(1, round(sw * scale)), max(1, round(sh * scale))
        resized = src.resize((rw, rh), Image.Resampling.LANCZOS)
        out = Image.new("RGBA", (cw, ch), (0, 0, 0, 255))
        out.alpha_composite(resized, ((cw - rw) // 2, (ch - rh) // 2))
        resized.close()
        src.close()
        return out

    if fit == "stretch":
        base = src.resize((cw, ch), Image.Resampling.LANCZOS)
    else:
        scale = max(cw / sw, ch / sh)
        rw, rh = max(1, round(sw * scale)), max(1, round(sh * scale))
        base = src.resize((rw, rh), Image.Resampling.LANCZOS)
    src.close()

    if zoom > 1.000001:
        zw, zh = max(1, round(base.width * zoom)), max(1, round(base.height * zoom))
        enlarged = base.resize((zw, zh), Image.Resampling.LANCZOS)
        base.close()
        base = enlarged

    overflow_x = max(0, base.width - cw)
    overflow_y = max(0, base.height - ch)
    left = round(overflow_x * px)
    top = round(overflow_y * py)
    out = base.crop((left, top, left + cw, top + ch))
    base.close()
    return out


def _save_static_image(image: Image.Image, *, prefer_jpeg: bool = False, quality: int = 95) -> tuple[bytes, str]:
    out = io.BytesIO()
    if prefer_jpeg:
        rgb = image.convert("RGB")
        try:
            rgb.save(out, format="JPEG", quality=quality, optimize=True, progressive=True, subsampling=0)
        finally:
            rgb.close()
        return out.getvalue(), ".jpg"
    image.save(out, format="PNG", optimize=True, compress_level=9)
    return out.getvalue(), ".png"


def _image_is_opaque(image: Image.Image) -> bool:
    if "A" not in image.getbands():
        return True
    alpha = image.getchannel("A")
    try:
        return alpha.getextrema()[0] == 255
    finally:
        alpha.close()



def _render_framed_gif_frames(
    path: Path,
    canvas: tuple[int, int],
    fit: str,
    zoom: float,
    pan_x: float,
    pan_y: float,
    preserve_alpha: bool = False,
) -> tuple[list[Image.Image], list[int], int]:
    """Render an existing GIF through the same Pillow framing used by stills.

    GIFs are already decoded/paletted media, and real samples showed FFmpeg's
    per-frame palettegen can become unpredictably slow after a resize. Keep this
    path in Pillow: decode one source frame at a time, frame it in full color,
    then quantize only at the final GIF encode.
    """
    frames: list[Image.Image] = []
    durations: list[int] = []
    try:
        with _open_gif(path) as im:
            loop = int(im.info.get("loop", 0))
            fallback = int(im.info.get("duration", 40) or 40)
            for frame_index in range(getattr(im, "n_frames", 1)):
                im.seek(frame_index)
                source = im.convert("RGBA" if preserve_alpha else "RGB")
                try:
                    rendered = _render_static_canvas(source, canvas, fit, zoom, pan_x, pan_y)
                    framed = rendered if preserve_alpha else rendered.convert("RGB")
                    if framed is not rendered:
                        rendered.close()
                finally:
                    source.close()
                framed.info = {}
                frames.append(framed)
                durations.append(_duration_for(im, fallback))
        return frames, durations, loop
    except Exception:
        _close_frames(frames)
        raise


def _quantize_local_frame(frame: Image.Image, colors: int) -> Image.Image:
    """Build one local GIF palette while reserving index 0 for binary alpha."""
    colors = max(2, min(256, int(colors)))
    if "A" not in frame.getbands():
        return frame.quantize(
            colors=colors,
            method=Image.Quantize.MEDIANCUT,
            dither=Image.Dither.NONE,
        )
    rgba = frame.convert("RGBA")
    alpha = rgba.getchannel("A")
    try:
        rgb = rgba.convert("RGB")
        try:
            quantized = rgb.quantize(
                colors=max(1, colors - 1),
                method=Image.Quantize.MEDIANCUT,
                dither=Image.Dither.NONE,
            )
        finally:
            rgb.close()
        palette = quantized.getpalette() or []
        source_indices = quantized.tobytes()
        alpha_bytes = alpha.tobytes()
        indexed = Image.frombytes("P", rgba.size, bytes(
            0 if a < 128 else min(255, i + 1)
            for i, a in zip(source_indices, alpha_bytes)
        ))
        indexed.putpalette(([0, 0, 0] + palette[:765] + [0] * 768)[:768])
        indexed.info["transparency"] = 0
        quantized.close()
        return indexed
    finally:
        alpha.close()
        rgba.close()


def _encode_local_palette_outputs(
    frames: list[Image.Image],
    durations: list[int],
    loop: int,
    boxes: list[tuple[int, int, int, int]],
    colors: int,
    box_indices: list[int] | None = None,
) -> list[bytes]:
    """Quantize each full frame once, then crop every synchronized output."""
    indices = list(range(len(boxes))) if box_indices is None else list(box_indices)
    paletted: list[Image.Image] = []
    try:
        for frame in frames:
            p = _quantize_local_frame(frame, colors)
            transparency = p.info.get("transparency")
            p.info = {} if transparency is None else {"transparency": transparency}
            paletted.append(p)
        return [_encode_paletted_crop(paletted, durations, loop, boxes[i]) for i in indices]
    finally:
        _close_frames(paletted)
        gc.collect()


def _resample_gif_frames(
    frames: list[Image.Image], durations: list[int], target_fps: float
) -> tuple[list[Image.Image], list[int], float]:
    """Select existing rendered frames on a centisecond GIF timeline."""
    total = sum(durations)
    if total <= 0 or not frames:
        return frames, durations, 0.0
    step = max(10, round((1000.0 / max(1.0, target_fps)) / 10.0) * 10)
    ends: list[int] = []
    elapsed = 0
    for duration in durations:
        elapsed += duration
        ends.append(elapsed)

    selected: list[Image.Image] = []
    out_durations: list[int] = []
    source_index = 0
    for t in range(0, total, step):
        while source_index < len(ends) - 1 and t >= ends[source_index]:
            source_index += 1
        duration = min(step, total - t)
        frame = frames[source_index]
        if selected and frame is selected[-1]:
            out_durations[-1] += duration
        else:
            selected.append(frame)
            out_durations.append(duration)
    effective_fps = len(selected) * 1000.0 / total
    return selected, out_durations, effective_fps


def _process_framed_guide_gif(
    path: Path,
    mode: str,
    limit: int,
    *,
    fit: str,
    zoom: float,
    pan_x: float,
    pan_y: float,
) -> tuple[bytes, dict]:
    """Guide framing tuned for GIF's real 160px profile footprint.

    Try native profile resolution at source FPS first. If full local palettes
    are too large, reduce palette depth to a healthy floor before sacrificing
    temporal density. Only probe a 2x canvas when the native result has enough
    byte headroom that the larger upload has a realistic chance of fitting.
    """
    info = _inspect_gif(path)
    floor = (160, 275) if mode == "guide_long" else (160, 160)
    start_canvas = _canvas_start_size(info, mode, 0, fit)
    frames, durations, loop = _render_framed_gif_frames(
        path, floor, fit, zoom, pan_x, pan_y, bool(info.get("transparent"))
    )
    passes = 0
    try:
        boxes = media_geometry_for(mode, *floor)["boxes"]
        total_ms = max(1, sum(durations))
        source_fps = len(frames) * 1000.0 / total_ms

        passes += 1
        outputs = _encode_local_palette_outputs(frames, durations, loop, boxes, 256)
        chosen_frames = frames
        chosen_durations = durations
        chosen_fps = source_fps
        chosen_canvas = floor
        colors = 256

        if _fits(outputs, limit):
            # ponytail: Guide GIFs use only 1x/2x resolution tiers. Steam shows
            # the native 160px-wide footprint, so a full resolution search costs
            # many animation encodes for little visible gain.
            if (
                start_canvas != floor
                and max(len(data) for data in outputs) < limit * 0.42
                and start_canvas[0] * start_canvas[1] * info["frame_count"] <= FRAME_PIXEL_BUDGET
            ):
                high_frames, high_durations, high_loop = _render_framed_gif_frames(
                    path, start_canvas, fit, zoom, pan_x, pan_y, bool(info.get("transparent"))
                )
                try:
                    passes += 1
                    high_boxes = media_geometry_for(mode, *start_canvas)["boxes"]
                    high_outputs = _encode_local_palette_outputs(
                        high_frames, high_durations, high_loop, high_boxes, 256
                    )
                    if _fits(high_outputs, limit):
                        outputs = high_outputs
                        chosen_canvas = start_canvas
                        chosen_fps = len(high_frames) * 1000.0 / max(1, sum(high_durations))
                finally:
                    _close_frames(high_frames)
        else:
            # At a 160px-wide Guide footprint, source motion is usually worth
            # more than the last palette entries. Keep source FPS while the
            # local palette remains healthy; only then trade temporal density.
            fitted = False
            for candidate_colors in (224, 192, 160, 128):
                passes += 1
                candidate = _encode_local_palette_outputs(
                    frames, durations, loop, boxes, candidate_colors
                )
                if _fits(candidate, limit):
                    outputs = candidate
                    colors = candidate_colors
                    fitted = True
                    break

            rates = []
            for rate in (source_fps * 2 / 3, 20.0, source_fps * 0.5, 16.0, 12.0, 10.0):
                rate = min(source_fps - 0.01, max(8.0, float(rate)))
                if rate > 0 and not any(abs(rate - prior) < 0.5 for prior in rates):
                    rates.append(rate)
            rates.sort(reverse=True)
            if not fitted:
                for rate in rates:
                    selected, selected_durations, effective = _resample_gif_frames(frames, durations, rate)
                    passes += 1
                    candidate = _encode_local_palette_outputs(
                        selected, selected_durations, loop, boxes, 256
                    )
                    if _fits(candidate, limit):
                        outputs = candidate
                        chosen_frames = selected
                        chosen_durations = selected_durations
                        chosen_fps = effective
                        fitted = True
                        break

            if not fitted:
                # Very hard Guide GIF: keep the lowest tested motion rate and
                # reduce local colors coarsely. This remains per-frame, avoiding
                # the washed global palette failure mode that motivated v6.
                selected, selected_durations, effective = _resample_gif_frames(frames, durations, 10.0)
                chosen_frames = selected
                chosen_durations = selected_durations
                chosen_fps = effective
                for candidate_colors in (224, 192, 160, 128, 96, 64, 48, 32, 24, 16):
                    passes += 1
                    candidate = _encode_local_palette_outputs(
                        selected, selected_durations, loop, boxes, candidate_colors
                    )
                    if _fits(candidate, limit):
                        outputs = candidate
                        colors = candidate_colors
                        fitted = True
                        break
                if not fitted:
                    raise CropError(
                        f"Could not fit this Guide GIF under {limit:,} bytes at the native profile size."
                    )

        patched = [_steam_patch(data) for data in outputs]
        names = ["long_guide.gif"] if mode == "guide_long" else ["guide.gif"]
        fps_adjusted = abs(chosen_fps - source_fps) > 0.5
        quality = f"Guide GIF · local {colors}-color palettes · {chosen_fps:.1f} FPS"
        if fps_adjusted:
            quality += f" (from {source_fps:.1f})"
        meta = {
            "engine": "Pillow framed GIF",
            "source_dimensions": [info["width"], info["height"]],
            "working_dimensions": list(chosen_canvas),
            "source_frame_count": info["frame_count"],
            "frame_count": len(chosen_frames),
            "source_fps": source_fps,
            "requested_fps": source_fps,
            "fps": chosen_fps,
            "fps_adjusted": fps_adjusted,
            "colors": colors,
            "sizes": [len(data) for data in patched],
            "quality_mode": quality,
            "exact": False,
            "patched": True,
            "output_names": names,
            "limit": limit,
            "passes": passes,
            "fit": fit,
            "zoom": zoom,
            "pan_x": pan_x,
            "pan_y": pan_y,
        }
        return _zip_outputs(patched, names), meta
    finally:
        _close_frames(frames)


def _process_framed_showcase_color_rescue(
    path: Path,
    mode: str,
    limit: int,
    legacy_colors: int,
    *,
    frame_height: int = 0,
    fit: str = "cover",
    zoom: float = 1.0,
    pan_x: float = 0.0,
    pan_y: float = 0.0,
) -> tuple[bytes, dict]:
    """Rescue a showcase whose source-FPS shared palette became pathological.

    The legacy result already proved source-FPS color is the bottleneck. Do not
    rediscover that with a large search: try only two useful motion/color tiers
    plus one safe correction. This keeps the fallback bounded and predictable.
    """
    info = _inspect_gif(path)
    canvas = _canvas_start_size(info, mode, int(frame_height or 0), fit)
    if canvas[0] * canvas[1] * info["frame_count"] > FRAME_PIXEL_BUDGET:
        raise CropError("Framed GIF is too large for the in-memory GIF path.")
    boxes = media_geometry_for(mode, *canvas)["boxes"]
    frames, durations, loop = _render_framed_gif_frames(
        path, canvas, fit, zoom, pan_x, pan_y, bool(info.get("transparent"))
    )
    try:
        total_ms = max(1, sum(durations))
        source_fps = len(frames) * 1000.0 / total_ms
        primary_rate = min(
            source_fps,
            max(10.0, min(20.0, source_fps * max(2, legacy_colors) / SHOWCASE_COLOR_FLOOR * 1.5)),
        )
        secondary_rate = min(source_fps, max(8.0, primary_rate * 0.8))
        plans = [
            (primary_rate, SHOWCASE_COLOR_FLOOR),
            (primary_rate, SHOWCASE_COLOR_FLOOR - 1),
            (primary_rate, 32),
            (secondary_rate, 48),
            (secondary_rate, 32),
        ]

        candidates = []
        passes = 0
        seen: set[tuple[int, tuple[int, ...], int]] = set()
        for rate, colors in plans:
            selected, selected_durations, effective = _resample_gif_frames(frames, durations, rate)
            signature = (len(selected), tuple(selected_durations), colors)
            if signature in seen:
                continue
            seen.add(signature)
            passes += 1
            outputs = _encode_local_palette_outputs(selected, selected_durations, loop, boxes, colors)
            if not _fits(outputs, limit):
                continue
            color_term = min(1.0, colors / 32.0)
            motion_term = min(1.0, effective / max(1.0, min(source_fps, 24.0)))
            score = 0.45 * color_term + 0.55 * motion_term + (0.08 if colors >= 32 else 0.0)
            candidates.append((score, effective, colors, selected, selected_durations, outputs))
            # 36 colors at the higher rescue rate is already the intended
            # healthy result; later tiers can only trade more motion for color.
            if colors >= SHOWCASE_COLOR_FLOOR - 1:
                break

        if not candidates:
            raise CropError(f"Could not protect showcase colors under {limit:,} bytes at this framing.")
        _, chosen_fps, colors, chosen_frames, chosen_durations, outputs = max(
            candidates, key=lambda item: item[0]
        )
        patched = [_steam_patch(data) for data in outputs]
        if not _fits(patched, limit):
            raise CropError("A color-protection output still exceeds the configured Steam byte limit.")
        names = [f"{i + 1}.gif" for i in range(len(patched))]
        quality = f"Framed GIF · local {colors}-color palettes · {chosen_fps:.1f} FPS"
        if abs(chosen_fps - source_fps) > 0.5:
            quality += f" (from {source_fps:.1f})"
        return _zip_outputs(patched, names), {
            "engine": "Pillow framed GIF",
            "source_dimensions": [info["width"], info["height"]],
            "working_dimensions": list(canvas),
            "source_frame_count": info["frame_count"],
            "frame_count": len(chosen_frames),
            "source_fps": source_fps,
            "requested_fps": source_fps,
            "fps": chosen_fps,
            "fps_adjusted": abs(chosen_fps - source_fps) > 0.5,
            "colors": colors,
            "sizes": [len(data) for data in patched],
            "quality_mode": quality,
            "exact": False,
            "patched": True,
            "output_names": names,
            "limit": limit,
            "passes": passes,
            "fit": fit,
            "zoom": zoom,
            "pan_x": pan_x,
            "pan_y": pan_y,
            "legacy_shared_colors": legacy_colors,
            "showcase_color_floor": SHOWCASE_COLOR_FLOOR,
        }
    finally:
        _close_frames(frames)



def process_framed_gif(
    path: Path,
    mode: str,
    limit: int = STEAM_LIMIT,
    *,
    frame_height: int = 0,
    fit: str = "cover",
    zoom: float = 1.0,
    pan_x: float = 0.0,
    pan_y: float = 0.0,
    legacy_colors: int = 0,
    canvas_override: tuple[int, int] | None = None,
) -> tuple[bytes, dict]:
    """Frame/crop a GIF without routing its already-decoded frames through FFmpeg."""
    validate_media_options(frame_height=frame_height, zoom=zoom, pan_x=pan_x, pan_y=pan_y, limit=limit)
    if mode not in {"artwork", "workshop", "single", "guide_long", "guide_square"}:
        raise CropError("Invalid framed GIF mode")
    if fit not in {"cover", "contain", "stretch"}:
        fit = "cover"
    if legacy_colors and mode in {"artwork", "workshop"}:
        return _process_framed_showcase_color_rescue(
            path, mode, limit, legacy_colors, frame_height=frame_height, fit=fit,
            zoom=zoom, pan_x=pan_x, pan_y=pan_y,
        )
    if mode in {"guide_long", "guide_square"}:
        return _process_framed_guide_gif(
            path, mode, limit, fit=fit, zoom=zoom, pan_x=pan_x, pan_y=pan_y
        )

    info = _inspect_gif(path)
    canvas = canvas_override or _canvas_start_size(info, mode, int(frame_height or 0), fit)
    if canvas[0] * canvas[1] * info["frame_count"] > FRAME_PIXEL_BUDGET:
        raise CropError("Framed GIF is too large for the in-memory GIF path.")
    geom = media_geometry_for(mode, *canvas)
    boxes = geom["boxes"]
    frames, durations, loop = _render_framed_gif_frames(
        path, canvas, fit, zoom, pan_x, pan_y, bool(info.get("transparent"))
    )
    passes = 0
    colors = 256
    try:
        total_ms = max(1, sum(durations))
        source_fps = len(frames) * 1000.0 / total_ms
        chosen_frames = frames
        chosen_durations = durations
        chosen_fps = source_fps

        # Keep per-frame 256-color palettes before sacrificing motion. Real
        # photographic GIFs looked far better at ~10-20 FPS / 256 colors than
        # at source FPS / tiny palettes, and this also avoids expensive palette
        # searches across all five synchronized Workshop crops.
        passes += 1
        outputs = _encode_local_palette_outputs(frames, durations, loop, boxes, 256)
        if not _fits(outputs, limit):
            target = max(range(len(outputs)), key=lambda i: len(outputs[i]))
            fitted = False
            seen_timelines: set[tuple[int, tuple[int, ...]]] = set()
            lowest: tuple[list[Image.Image], list[int], float] | None = None

            rates = []
            for rate in (
                source_fps * 2 / 3,
                20.0,
                source_fps * 0.5,
                16.0,
                12.0,
                10.0,
                8.0,
            ):
                rate = min(source_fps - 0.01, max(8.0, float(rate)))
                if rate > 0 and not any(abs(rate - prior) < 0.5 for prior in rates):
                    rates.append(rate)
            rates.sort(reverse=True)

            for rate in rates:
                selected, selected_durations, effective = _resample_gif_frames(frames, durations, rate)
                signature = (len(selected), tuple(selected_durations))
                if signature in seen_timelines:
                    continue
                seen_timelines.add(signature)
                lowest = (selected, selected_durations, effective)

                # Probe only the crop that was largest at source timing. Once it
                # fits, validate every synchronized crop at the same frame rate.
                passes += 1
                probe = _encode_local_palette_outputs(
                    selected, selected_durations, loop, boxes, 256, [target]
                )[0]
                if len(probe) >= limit:
                    continue

                passes += 1
                candidate = _encode_local_palette_outputs(
                    selected, selected_durations, loop, boxes, 256
                )
                if _fits(candidate, limit):
                    outputs = candidate
                    chosen_frames = selected
                    chosen_durations = selected_durations
                    chosen_fps = effective
                    fitted = True
                    break

            if not fitted:
                if lowest is None:
                    lowest = _resample_gif_frames(frames, durations, 8.0)
                selected, selected_durations, effective = lowest
                chosen_frames = selected
                chosen_durations = selected_durations
                chosen_fps = effective

                # ponytail: Only hard cases that still miss at the lowest useful
                # motion tier get a coarse palette ladder. If a real reference
                # shows a visible cliff here, add one bounded interpolation pass.
                for candidate_colors in (224, 192, 160, 128, 96, 64, 48, 32, 24, 16):
                    passes += 1
                    probe = _encode_local_palette_outputs(
                        selected, selected_durations, loop, boxes, candidate_colors, [target]
                    )[0]
                    if len(probe) >= limit:
                        continue
                    passes += 1
                    candidate = _encode_local_palette_outputs(
                        selected, selected_durations, loop, boxes, candidate_colors
                    )
                    if _fits(candidate, limit):
                        outputs = candidate
                        colors = candidate_colors
                        fitted = True
                        break
                if not fitted:
                    raise CropError(
                        f"Could not make every GIF fit under {limit:,} bytes at this framing."
                    )

        patched = [_steam_patch(data) for data in outputs]
        names = ["single.gif"] if mode == "single" else [f"{i + 1}.gif" for i in range(len(patched))]
        fps_adjusted = abs(chosen_fps - source_fps) > 0.5
        quality = f"Framed GIF · local {colors}-color palettes · {chosen_fps:.1f} FPS"
        if fps_adjusted:
            quality += f" (from {source_fps:.1f})"
        meta = {
            "engine": "Pillow framed GIF",
            "source_dimensions": [info["width"], info["height"]],
            "working_dimensions": list(canvas),
            "source_frame_count": info["frame_count"],
            "frame_count": len(chosen_frames),
            "source_fps": source_fps,
            "requested_fps": source_fps,
            "fps": chosen_fps,
            "fps_adjusted": fps_adjusted,
            "colors": colors,
            "sizes": [len(data) for data in patched],
            "quality_mode": quality,
            "exact": False,
            "patched": True,
            "output_names": names,
            "limit": limit,
            "passes": passes,
            "fit": fit,
            "zoom": zoom,
            "pan_x": pan_x,
            "pan_y": pan_y,
            "geometry": {k: v for k, v in geom.items() if k != "boxes"},
            "transparent": bool(info.get("transparent")),
        }
        return _zip_outputs(patched, names), meta
    finally:
        _close_frames(frames)


def process_static_image(
    path: Path,
    mode: str,
    limit: int = STEAM_LIMIT,
    *,
    frame_height: int = 0,
    fit: str = "cover",
    zoom: float = 1.0,
    pan_x: float = 0.0,
    pan_y: float = 0.0,
    tint: tuple[float, float, float, float] = (1, 0, 0, 0),
) -> tuple[bytes, dict]:
    """Crop a still image with the same Steam geometry; output lossless PNG when practical."""
    validate_media_options(frame_height=frame_height, zoom=zoom, pan_x=pan_x, pan_y=pan_y, limit=limit)
    _tint_filter(tint)
    if mode not in {"artwork", "workshop", "single", "optimize", "guide_long", "guide_square"}:
        raise CropError("Invalid mode")
    if fit not in {"cover", "contain", "stretch"}:
        fit = "cover"

    info = _probe_static_image(path)
    source_size = (info["width"], info["height"])
    source_suffix = path.suffix.lower()

    # Optimize Only should not transcode an already-small still image for no reason.
    if tint == (1, 0, 0, 0) and mode == "optimize" and path.stat().st_size < limit and source_suffix in {".png", ".jpg", ".jpeg"}:
        ext = ".jpg" if source_suffix in {".jpg", ".jpeg"} else source_suffix
        name = f"image{ext}"
        data = path.read_bytes()
        meta = {
            "engine": "Static image passthrough",
            "source_dimensions": list(source_size),
            "working_dimensions": list(source_size),
            "sizes": [len(data)],
            "quality_mode": "Original image unchanged",
            "exact": True,
            "output_names": [name],
            "patched": False,
        }
        return _zip_outputs([data], [name]), meta

    canvas = _canvas_start_size(info, mode, int(frame_height or 0), fit)
    prefer_jpeg = source_suffix in {".jpg", ".jpeg"}

    with Image.open(path) as source:
        framed = _render_static_canvas(source, canvas, fit, zoom, pan_x, pan_y) if mode != "optimize" else _normalized_static_image(source)
    try:
        if tint != (1, 0, 0, 0):
            tinted = framed.point([min(255, math.floor(v * tint[0] + offset * 255 + 0.5)) for offset in tint[1:] for v in range(256)] + list(range(256)))
            framed.close()
            framed = tinted
        if mode == "optimize" and max(framed.size) > LARGE_DIMENSION_TRIGGER:
            framed.thumbnail((LARGE_DIMENSION_TRIGGER, LARGE_DIMENSION_TRIGGER), Image.Resampling.LANCZOS)
            canvas = framed.size

        geom = media_geometry_for(mode, framed.width, framed.height)
        pieces = [framed.crop(box) for box in geom["boxes"]]
        outputs: list[bytes] = []
        names: list[str] = []
        try:
            for i, piece in enumerate(pieces):
                data, ext = _save_static_image(piece, prefer_jpeg=prefer_jpeg)
                if len(data) >= limit and (prefer_jpeg or _image_is_opaque(piece)):
                    # Static JPEGs can cheaply trade a little compression quality
                    # before we consider changing dimensions. Opaque photographic
                    # PNG/WebP/BMP inputs get the same escape hatch.
                    for quality in (92, 88, 84, 80, 75):
                        data, ext = _save_static_image(piece, prefer_jpeg=True, quality=quality)
                        if len(data) < limit:
                            break
                if len(data) >= limit:
                    raise CropError(
                        f"Static image output {i + 1} is {len(data):,} bytes, above the {limit:,}-byte target. "
                        "Lower the frame height or use a smaller source."
                    )
                outputs.append(data)
                if mode == "guide_long":
                    names.append(f"long_guide{ext}")
                elif mode == "guide_square":
                    names.append(f"guide{ext}")
                elif mode == "single":
                    names.append(f"single{ext}")
                elif mode == "optimize":
                    names.append(f"image{ext}")
                else:
                    names.append(f"{i + 1}{ext}")
        finally:
            for piece in pieces:
                piece.close()

        meta = {
            "engine": "Pillow static image",
            "source_dimensions": list(source_size),
            "working_dimensions": [framed.width, framed.height],
            "sizes": [len(data) for data in outputs],
            "quality_mode": "Static image · high quality",
            "exact": False,
            "output_names": names,
            "patched": False,
        }
        return _zip_outputs(outputs, names), meta
    finally:
        framed.close()


def get_geometry(mode: str, width: int, height: int) -> dict:
    if mode not in {"artwork", "workshop"}:
        raise CropError(f"Unknown showcase mode: {mode}")
    if width <= 0 or height <= 0:
        raise CropError("Invalid image dimensions.")
    try:
        geometry = media_geometry_for(mode, width, height)
    except MediaError as exc:
        raise CropError(str(exc)) from exc
    if mode == "artwork":
        geometry["left_offset"] = geometry["boxes"][1][0]
    return {"mode": mode, "width": width, "height": height, **geometry}


def _inspect_gif(path: Path) -> dict:
    try:
        with _open_gif(path) as im:
            if im.format != "GIF":
                raise CropError("This build accepts animated/static GIF files only.")
            frame_count = getattr(im, "n_frames", 1)
            loop = int(im.info.get("loop", 0))
            transparent = False
            for frame_index in range(frame_count):
                im.seek(frame_index)
                alpha = im.convert("RGBA").getchannel("A")
                transparent = alpha.getextrema()[0] < 255
                alpha.close()
                if transparent:
                    break
            return {
                "width": im.width,
                "height": im.height,
                "frame_count": frame_count,
                "loop": loop,
                "transparent": transparent,
            }
    except CropError:
        raise
    except Exception as exc:
        raise CropError(f"Could not read GIF: {exc}") from exc


def _duration_for(im: Image.Image, fallback: int) -> int:
    duration = im.info.get("duration")
    if duration is None or duration <= 0:
        return fallback
    return int(duration)


def _frame_unique_colors(img: Image.Image, cutoff: int = 257) -> int:
    colors = img.getcolors(maxcolors=cutoff)
    return cutoff if colors is None else len(colors)


def _fit_size(width: int, height: int, max_dimension: int) -> tuple[int, int]:
    if max(width, height) <= max_dimension:
        return width, height
    scale = max_dimension / max(width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _working_size(width: int, height: int, frame_count: int) -> tuple[tuple[int, int], list[str]]:
    """Choose a safe, quality-first starting size for very large animations."""
    reasons: list[str] = []
    w, h = width, height

    if max(w, h) > LARGE_DIMENSION_TRIGGER:
        w, h = _fit_size(w, h, LARGE_DIMENSION_TRIGGER)
        reasons.append(f"source exceeded {LARGE_DIMENSION_TRIGGER}px")

    pixels = frame_count * w * h
    if pixels > FRAME_PIXEL_BUDGET:
        scale = math.sqrt(FRAME_PIXEL_BUDGET / pixels)
        w = max(1, math.floor(w * scale))
        h = max(1, math.floor(h * scale))
        reasons.append("animation was reduced further by the memory safety budget")

    return (w, h), reasons


def _render_source_frames(path: Path, target_size: tuple[int, int] | None = None):
    """Decode every GIF frame as a viewer sees it, optionally downscaling once."""
    im = _open_gif(path)
    if getattr(im, "n_frames", 1) < 1:
        raise CropError("GIF has no frames.")
    loop = int(im.info.get("loop", 0))
    fallback_duration = int(im.info.get("duration", 100) or 100)
    frames: list[Image.Image] = []
    durations: list[int] = []

    for i in range(im.n_frames):
        im.seek(i)
        rgb = im.convert("RGB")
        if target_size and rgb.size != target_size:
            rgb = rgb.resize(target_size, Image.Resampling.LANCZOS)
        rgb.info = {}
        frames.append(rgb.copy())
        durations.append(_duration_for(im, fallback_duration))

    im.close()
    return frames, durations, loop


def _resize_frames(frames: list[Image.Image], size: tuple[int, int]) -> list[Image.Image]:
    if frames[0].size == size:
        return [frame.copy() for frame in frames]
    result = []
    for frame in frames:
        resized = frame.resize(size, Image.Resampling.LANCZOS)
        resized.info = {}
        result.append(resized)
    return result


def _close_frames(frames: list[Image.Image]):
    for frame in frames:
        try:
            frame.close()
        except Exception:
            pass


def _encode_rgb_crop(
    frames: list[Image.Image],
    durations: list[int],
    loop: int,
    box,
    require_exact: bool,
) -> tuple[bytes, bool]:
    """Encode a crop using exact per-frame palettes when possible."""
    paletted: list[Image.Image] = []
    exact_possible = True

    try:
        for frame in frames:
            crop = frame.crop(box)
            crop.info = {}
            if _frame_unique_colors(crop) > 256:
                exact_possible = False
                crop.close()
                if require_exact:
                    return b"", False
                continue
            p = _quantize_local_frame(crop, 256)
            transparency = p.info.get("transparency")
            p.info = {} if transparency is None else {"transparency": transparency}
            if require_exact:
                compare_mode = "RGBA" if transparency is not None else "RGB"
                original = crop.convert(compare_mode)
                decoded = p.convert(compare_mode)
                try:
                    mismatch = ImageChops.difference(original, decoded).getbbox() is not None
                finally:
                    original.close()
                    decoded.close()
            crop.close()
            if require_exact and mismatch:
                p.close()
                return b"", False
            paletted.append(p)

        if not paletted:
            return b"", exact_possible
        out = io.BytesIO()
        transparent = any(frame.info.get("transparency") is not None for frame in paletted)
        options = {
            "format": "GIF", "save_all": True, "append_images": paletted[1:],
            "loop": loop, "duration": durations,
            "optimize": not transparent, "disposal": 2 if transparent else 1,
        }
        if transparent:
            options.update(transparency=0, include_color_table=True)
        paletted[0].save(out, **options)
        return out.getvalue(), exact_possible
    finally:
        _close_frames(paletted)


def _encode_paletted_crop(frames: list[Image.Image], durations: list[int], loop: int, box) -> bytes:
    """Encode frames that already share one uniform source palette."""
    crops = []
    try:
        for frame in frames:
            crop = frame.crop(box)
            transparency = frame.info.get("transparency")
            crop.info = {} if transparency is None else {"transparency": transparency}
            crops.append(crop)
        out = io.BytesIO()
        transparent = any(frame.info.get("transparency") is not None for frame in crops)
        options = {
            "format": "GIF", "save_all": True, "append_images": crops[1:],
            "loop": loop, "duration": durations,
            "optimize": not transparent, "disposal": 2 if transparent else 1,
        }
        if transparent:
            options.update(transparency=0, include_color_table=True)
        crops[0].save(out, **options)
        return out.getvalue()
    finally:
        _close_frames(crops)


def _steam_patch(data: bytes) -> bytes:
    """Apply the same final-byte style patch used by p1ayer for Steam uploads."""
    if not data:
        return data
    i = len(data) - 1
    while i >= 0 and data[i] == 0:
        i -= 1
    if i < 0:
        raise CropError("Could not patch empty GIF data.")
    return data[:i] + b"\x21"


def _fits(outputs: list[bytes], limit: int) -> bool:
    return all(len(x) < limit for x in outputs)


def _palette_indices(frame_count: int) -> list[int]:
    if frame_count <= PALETTE_SAMPLE_FRAMES:
        return list(range(frame_count))
    # Evenly span the whole animation instead of only sampling the beginning.
    last = frame_count - 1
    return sorted({round(i * last / (PALETTE_SAMPLE_FRAMES - 1)) for i in range(PALETTE_SAMPLE_FRAMES)})


def _build_palette_sample(frames: list[Image.Image]) -> Image.Image:
    """Build a bounded, time-spanning contact sheet for one stable palette."""
    w, h = frames[0].size
    scale = min(1.0, 220 / w, 140 / h)
    tw = max(1, round(w * scale))
    th = max(1, round(h * scale))
    indices = _palette_indices(len(frames))
    # Keep the sample in temporal order. Pillow's median-cut implementation can
    # make slightly different choices from the same histogram when pixels are
    # arranged differently; this vertical strip reproduces the quality behavior
    # used by the earlier hand-tuned Guide result while staying bounded.
    sheet = Image.new("RGB", (tw, th * len(indices)))
    for n, frame_index in enumerate(indices):
        thumb = frames[frame_index].resize((tw, th), Image.Resampling.NEAREST)
        sheet.paste(thumb, (0, n * th))
        thumb.close()
    return sheet


def _uniform_palette_frames(
    frames: list[Image.Image], sample: Image.Image, colors: int
) -> list[Image.Image]:
    palette = sample.quantize(
        colors=colors,
        method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.NONE,
    )
    palette.info = {}
    result = []
    try:
        for frame in frames:
            p = frame.quantize(palette=palette, dither=Image.Dither.NONE)
            p.info = {}
            result.append(p)
        return result
    finally:
        palette.close()


def _encode_uniform_all(
    frames: list[Image.Image],
    durations: list[int],
    loop: int,
    boxes: list[tuple[int, int, int, int]],
    sample: Image.Image,
    colors: int,
) -> list[bytes]:
    pframes = _uniform_palette_frames(frames, sample, colors)
    try:
        return [_encode_paletted_crop(pframes, durations, loop, box) for box in boxes]
    finally:
        _close_frames(pframes)
        gc.collect()


def _probe_uniform_box(
    frames: list[Image.Image],
    durations: list[int],
    loop: int,
    box,
    sample: Image.Image,
    colors: int,
) -> bytes:
    pframes = _uniform_palette_frames(frames, sample, colors)
    try:
        return _encode_paletted_crop(pframes, durations, loop, box)
    finally:
        _close_frames(pframes)
        gc.collect()


def _best_uniform_palette_fast(
    frames: list[Image.Image],
    durations: list[int],
    loop: int,
    boxes: list[tuple[int, int, int, int]],
    limit: int,
    reference_sizes: list[int] | None = None,
    source_file_size: int | None = None,
    probe_256_when_unknown: bool = False,
) -> tuple[list[bytes], int]:
    """Fast bounded shared-palette search used by multi-crop showcases."""
    sample = _build_palette_sample(frames)
    try:
        sentinel = max(
            range(len(boxes)),
            key=lambda i: reference_sizes[i] if reference_sizes else (boxes[i][2] - boxes[i][0]),
        )
        box = boxes[sentinel]

        def probe(colors: int) -> int:
            return len(_probe_uniform_box(frames, durations, loop, box, sample, colors))

        if reference_sizes:
            reference_size = reference_sizes[sentinel]
        elif probe_256_when_unknown:
            reference_size = probe(256)
            if reference_size < limit:
                outputs = _encode_uniform_all(frames, durations, loop, boxes, sample, 256)
                if _fits(outputs, limit):
                    return outputs, 256
                reference_size = max(len(x) for x in outputs)
        else:
            source_w = frames[0].width
            reference_size = max(
                1,
                round((source_file_size or limit * 2) * ((box[2] - box[0]) / source_w)),
            )

        ratio = min(1.0, limit / max(reference_size, 1))
        guess = max(2, min(256, round(256 * (ratio ** 3))))
        first_size = probe(guess)
        best = guess

        if first_size < limit:
            if guess < 256:
                growth = (limit / max(first_size, 1)) ** 2
                upper = min(256, max(guess + 1, round(guess * growth)))
                second_size = probe(upper)
                if second_size < limit:
                    best = upper
                elif second_size > first_size and upper > guess + 1:
                    frac = (limit - first_size) / (second_size - first_size)
                    best = max(guess, min(upper - 1, math.floor(guess + frac * (upper - guess))))
        else:
            shrink = (limit / max(first_size, 1)) ** 2
            lower = max(2, min(guess - 1, math.floor(guess * shrink)))
            second_size = probe(lower)
            if second_size < limit:
                best = lower
                if first_size > second_size and guess > lower + 1:
                    frac = (limit - second_size) / (first_size - second_size)
                    best = max(lower, min(guess - 1, math.floor(lower + frac * (guess - lower))))
            else:
                best = max(2, math.floor(lower * (limit / max(second_size, 1)) ** 2))

        outputs = _encode_uniform_all(frames, durations, loop, boxes, sample, best)
        if _fits(outputs, limit):
            return outputs, best

        worst = max(len(x) for x in outputs)
        corrected = max(2, min(best - 1, math.floor(best * (limit / worst) ** 2)))
        outputs = _encode_uniform_all(frames, durations, loop, boxes, sample, corrected)
        if _fits(outputs, limit):
            return outputs, corrected

        # One final conservative correction avoids failing on unusual tiles.
        worst = max(len(x) for x in outputs)
        corrected2 = max(2, min(corrected - 1, math.floor(corrected * (limit / worst) ** 2)))
        outputs = _encode_uniform_all(frames, durations, loop, boxes, sample, corrected2)
        if _fits(outputs, limit):
            return outputs, corrected2

        raise CropError("Could not make every showcase crop fit the configured byte limit.")
    finally:
        sample.close()


def _best_uniform_palette(
    frames: list[Image.Image],
    durations: list[int],
    loop: int,
    boxes: list[tuple[int, int, int, int]],
    limit: int,
    reference_sizes: list[int] | None = None,
    precomputed_256: list[bytes] | None = None,
) -> tuple[list[bytes], int]:
    """Find a high shared color count that keeps every output below the limit."""
    sample = _build_palette_sample(frames)
    try:
        if precomputed_256 is None:
            outputs_256 = _encode_uniform_all(frames, durations, loop, boxes, sample, 256)
        else:
            outputs_256 = precomputed_256

        if _fits(outputs_256, limit):
            return outputs_256, 256

        sentinel = max(
            range(len(boxes)),
            key=lambda i: reference_sizes[i] if reference_sizes else len(outputs_256[i]),
        )
        box = boxes[sentinel]
        size_256 = len(outputs_256[sentinel])

        # The first estimate avoids wasting several probes near obviously bad
        # color counts, then a bounded binary refinement keeps runtime sane.
        ratio = min(1.0, limit / max(size_256, 1))
        guess = max(2, min(255, round(256 * (ratio ** 1.8))))
        low, high = 2, 255
        best_color: int | None = None
        best_data: bytes | None = None
        seen: dict[int, int] = {256: size_256}

        for probe_index in range(6):
            if guess in seen:
                size = seen[guess]
                data = None
            else:
                data = _probe_uniform_box(frames, durations, loop, box, sample, guess)
                size = len(data)
                seen[guess] = size

            if size < limit:
                if best_color is None or guess > best_color:
                    best_color = guess
                    best_data = data
                low = guess + 1
            else:
                high = guess - 1

            if low > high:
                break
            guess = (low + high) // 2

        if best_color is None:
            data2 = _probe_uniform_box(frames, durations, loop, box, sample, 2)
            if len(data2) >= limit:
                raise CropError("Even a 2-color GIF cannot fit the configured byte limit at this resolution.")
            best_color = 2
            best_data = data2
        else:
            # Binary search is intentionally bounded for speed. Spend at most
            # three tiny finishing probes to avoid leaving easy quality on the
            # table when the estimate landed a couple of colors low.
            for candidate in range(best_color + 1, min(256, best_color + 4)):
                data = _probe_uniform_box(frames, durations, loop, box, sample, candidate)
                if len(data) < limit:
                    best_color = candidate
                    best_data = data
                else:
                    break

        outputs = _encode_uniform_all(frames, durations, loop, boxes, sample, best_color)
        if _fits(outputs, limit):
            return outputs, best_color

        # A different tile can occasionally compress worse than the sentinel.
        # Correct the *shared* palette downward and re-encode every tile alike.
        worst = max(len(x) for x in outputs)
        corrected = max(2, min(best_color - 1, math.floor(best_color * (limit / worst) ** 1.6)))
        for _ in range(3):
            outputs = _encode_uniform_all(frames, durations, loop, boxes, sample, corrected)
            if _fits(outputs, limit):
                return outputs, corrected
            if corrected <= 2:
                break
            worst = max(len(x) for x in outputs)
            corrected = max(2, min(corrected - 1, math.floor(corrected * (limit / worst) ** 1.6)))

        raise CropError("Could not make every GIF fit the configured byte limit at this resolution.")
    finally:
        sample.close()


def _zip_outputs(outputs: list[bytes], names: list[str]) -> bytes:
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in zip(names, outputs):
            zf.writestr(name, data)
    return zip_buffer.getvalue()


def _process_showcase(path: Path, mode: str, limit: int, info: dict) -> tuple[bytes, dict]:
    source_size = (info["width"], info["height"])
    safe_size, resize_reasons = _working_size(*source_size, info["frame_count"])
    normalized_for_safety = safe_size != source_size
    native_width = 613 if mode == "artwork" else 632

    # Exact source pixels are always the first choice when the animation is small
    # enough to decode safely. If exact output cannot fit, keeping 853/1000px of
    # hidden horizontal resolution only burns the 5 MB budget and forces tiny
    # palettes. Steam ultimately displays these showcases on a 613/632px canvas,
    # so the lossy fallback normalizes to that native profile width before color
    # reduction. This is a large quality win on real Artwork GIFs (15→55 colors
    # on the Zelda regression) while leaving every exact-fit GIF byte-identical.
    if normalized_for_safety and safe_size[0] > native_width:
        decode_size = (native_width, max(1, round(source_size[1] * native_width / source_size[0])))
        resize_reasons = resize_reasons + [f"lossy fallback normalized to Steam's {native_width}px showcase width"]
    else:
        decode_size = safe_size

    geometry = get_geometry(mode, *decode_size)
    frames, durations, loop = _render_source_frames(path, decode_size if decode_size != source_size else None)

    exact_outputs: list[bytes] = []
    exact_possible = not normalized_for_safety
    exact_reason = None
    working_size = decode_size

    try:
        if exact_possible:
            source_geometry = get_geometry(mode, *source_size)
            # decode_size == source_size whenever exact_possible is true.
            geometry = source_geometry
            for idx, box in enumerate(geometry["boxes"], 1):
                data, crop_exact = _encode_rgb_crop(frames, durations, loop, box, require_exact=True)
                if not crop_exact:
                    exact_possible = False
                    exact_reason = f"Crop {idx} has more than 256 rendered colors in at least one frame."
                    break
                exact_outputs.append(data)

        if exact_possible and len(exact_outputs) == len(geometry["boxes"]) and _fits(exact_outputs, limit):
            outputs = exact_outputs
            quality_mode = "pixel-exact lossless"
            source_colors = None
            exact = True
            working_size = source_size
        else:
            reference_sizes = None
            if normalized_for_safety:
                exact_reason = "Oversized source was high-quality downscaled before Steam cropping."
            else:
                if exact_possible and exact_reason is None:
                    exact_reason = "At least one pixel-exact crop exceeds the configured byte limit."

                # Lossy showcase fallback: resize once to Steam's real profile
                # width instead of quantizing a larger image the profile will
                # downscale anyway. This spends bytes on color rather than hidden
                # pixels and preserves the original FPS/timing.
                if source_size[0] > native_width:
                    fallback_size = (native_width, max(1, round(source_size[1] * native_width / source_size[0])))
                    resized_frames = _resize_frames(frames, fallback_size)
                    _close_frames(frames)
                    frames = resized_frames
                    working_size = fallback_size
                    geometry = get_geometry(mode, *working_size)
                    resize_reasons = resize_reasons + [f"lossy fallback normalized to Steam's {native_width}px showcase width"]
                else:
                    working_size = source_size

            exact_outputs.clear()
            gc.collect()
            outputs, source_colors = _best_uniform_palette_fast(
                frames,
                durations,
                loop,
                geometry["boxes"],
                limit,
                reference_sizes=reference_sizes,
                source_file_size=path.stat().st_size,
                probe_256_when_unknown=(working_size != source_size),
            )
            if working_size != source_size:
                quality_mode = f"Steam-native {working_size[0]}×{working_size[1]}, shared {source_colors}-color fallback"
            else:
                quality_mode = f"uniform {source_colors}-color fallback"
            exact = False

        patched = [_steam_patch(x) for x in outputs]
        if not _fits(patched, limit):
            raise CropError("An output still exceeds the configured Steam byte limit.")

        names = [f"{i}.gif" for i in range(1, len(patched) + 1)]
        result = {
            "mode": mode,
            "geometry": geometry,
            "source_dimensions": list(source_size),
            "working_dimensions": list(working_size),
            "resized": working_size != source_size,
            "resize_reasons": resize_reasons,
            "frame_count": info["frame_count"],
            "exact": exact,
            "exact_reason": exact_reason,
            "source_colors": source_colors,
            "sizes": [len(x) for x in patched],
            "quality_mode": quality_mode,
            "limit": limit,
            "patched": True,
            "output_names": names,
        }
        return _zip_outputs(patched, names), result
    finally:
        _close_frames(frames)


def _guide_next_size(
    master_size: tuple[int, int],
    current_size: tuple[int, int],
    encoded_size: int,
    limit: int,
    floor_height: int,
) -> tuple[int, int]:
    mw, mh = master_size
    cw, ch = current_size
    predicted = math.sqrt(limit / max(encoded_size, 1)) * 0.995
    factor = max(GUIDE_SCALE_MIN, min(GUIDE_SCALE_MAX, predicted))
    next_h = max(floor_height, math.floor(ch * factor))
    # Avoid spending a whole expensive encode on a size only a few pixels above
    # the preferred Guide floor. This keeps the descent steady without a nearly
    # duplicate final step.
    if next_h <= round(floor_height * 1.08):
        next_h = floor_height
    if next_h >= ch:
        next_h = max(floor_height, ch - 1)
    next_w = max(1, round(mw * next_h / mh))
    return next_w, next_h




def _worker_command(*args: str) -> list[str]:
    """Invoke this app's hidden worker commands in source or frozen builds."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, str(Path(__file__).resolve()), *args]


def _legacy_gif_subprocess(path: Path, mode: str, limit: int) -> tuple[bytes, dict]:
    """Run exact-first GIF processing in a fresh process.

    Pillow's GIF optimizer can become dramatically slower after repeated hard
    encodes in one interpreter. The browser server is long-lived, so isolate
    each legacy GIF request just like the framed/Guide workers already do.
    """
    out_path = None
    meta_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as out_tmp:
            out_path = Path(out_tmp.name)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".json") as meta_tmp:
            meta_path = Path(meta_tmp.name)
        cmd = _worker_command(
            "_legacy-gif-worker", str(path), mode, str(limit), str(out_path), str(meta_path)
        )
        try:
            completed = subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=300,
            )
        except subprocess.TimeoutExpired as exc:
            raise CropError("GIF optimizer worker timed out on this unusually hard animation.") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip() or "unknown worker error"
            raise CropError(f"GIF optimizer worker failed: {detail}")
        return out_path.read_bytes(), json.loads(meta_path.read_text(encoding="utf-8"))
    finally:
        for tmp in (out_path, meta_path):
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass


def _legacy_gif_worker(input_path: Path, mode: str, limit: int, output_path: Path, meta_path: Path):
    data, meta = process_gif(input_path, mode, limit)
    output_path.write_bytes(data)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


def _framed_gif_subprocess(
    path: Path,
    mode: str,
    limit: int,
    *,
    frame_height: int = 0,
    fit: str = "cover",
    zoom: float = 1.0,
    pan_x: float = 0.0,
    pan_y: float = 0.0,
    legacy_colors: int = 0,
) -> tuple[bytes, dict]:
    """Isolate transformed-GIF encoding from Pillow's long-lived process state."""
    out_path = None
    meta_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as out_tmp:
            out_path = Path(out_tmp.name)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".json") as meta_tmp:
            meta_path = Path(meta_tmp.name)
        cmd = _worker_command(
            "_framed-gif-worker",
            str(path), mode, str(limit), str(frame_height), fit,
            f"{zoom:.8f}", f"{pan_x:.8f}", f"{pan_y:.8f}",
            str(out_path), str(meta_path),
            "--legacy-colors", str(int(legacy_colors or 0)),
        )
        try:
            completed = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=240,
            )
        except subprocess.TimeoutExpired as exc:
            raise CropError("Framed GIF worker timed out. Try a shorter/smaller GIF or lower frame height.") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip() or "unknown worker error"
            raise CropError(f"Framed GIF worker failed: {detail}")
        return out_path.read_bytes(), json.loads(meta_path.read_text(encoding="utf-8"))
    finally:
        for tmp in (out_path, meta_path):
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass


def _framed_gif_worker(
    input_path: Path,
    mode: str,
    limit: int,
    frame_height: int,
    fit: str,
    zoom: float,
    pan_x: float,
    pan_y: float,
    output_path: Path,
    meta_path: Path,
    legacy_colors: int = 0,
):
    data, meta = process_framed_gif(
        input_path, mode, limit,
        frame_height=frame_height,
        fit=fit,
        zoom=zoom,
        pan_x=pan_x,
        pan_y=pan_y,
        legacy_colors=legacy_colors,
    )
    output_path.write_bytes(data)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


def _run_guide_subprocess(cmd: list[str], noun: str):
    """Keep a broken encoder worker from hanging the local UI forever."""
    try:
        completed = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        raise CropError(f"{noun} timed out on this unusually hard animation.") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or "unknown worker error"
        raise CropError(f"{noun} failed: {detail}")
    return completed


def _guide_palette_subprocess(
    path: Path, size: tuple[int, int], limit: int
) -> tuple[bytes, int]:
    """Run the expensive final Guide palette search in a fresh Python process.

    Pillow's GIF optimizer can become dramatically slower after many animation
    encodes in one process. Guide mode deliberately tries several resolutions,
    so resetting the encoder here avoids that pathological slowdown.
    """
    out_path = None
    meta_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".gif") as out_tmp:
            out_path = Path(out_tmp.name)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".json") as meta_tmp:
            meta_path = Path(meta_tmp.name)

        cmd = _worker_command(
            "_guide-worker",
            str(path),
            str(size[0]),
            str(size[1]),
            str(limit),
            str(out_path),
            str(meta_path),
        )
        _run_guide_subprocess(cmd, "Guide palette worker")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return out_path.read_bytes(), int(meta["colors"])
    finally:
        for tmp in (out_path, meta_path):
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass


def _guide_worker(input_path: Path, size: tuple[int, int], limit: int, output_path: Path, meta_path: Path):
    frames, durations, loop = _render_source_frames(input_path, size)
    try:
        outputs, colors = _best_uniform_palette_fast(
            frames,
            durations,
            loop,
            [(0, 0, size[0], size[1])],
            limit,
            probe_256_when_unknown=True,
        )
        output_path.write_bytes(outputs[0])
        meta_path.write_text(json.dumps({"colors": colors}), encoding="utf-8")
    finally:
        _close_frames(frames)


def _guide_probe_worker(input_path: Path, size: tuple[int, int], colors: int, output_path: Path):
    frames, durations, loop = _render_source_frames(input_path, size)
    try:
        sample = _build_palette_sample(frames)
        try:
            outputs = _encode_uniform_all(
                frames,
                durations,
                loop,
                [(0, 0, size[0], size[1])],
                sample,
                colors,
            )
        finally:
            sample.close()
        output_path.write_bytes(outputs[0])
    finally:
        _close_frames(frames)


def _guide_probe_subprocess(path: Path, size: tuple[int, int], colors: int = 256) -> bytes:
    out_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".gif") as out_tmp:
            out_path = Path(out_tmp.name)
        cmd = _worker_command(
            "_guide-probe-worker",
            str(path),
            str(size[0]),
            str(size[1]),
            str(colors),
            str(out_path),
        )
        _run_guide_subprocess(cmd, "Guide probe worker")
        return out_path.read_bytes()
    finally:
        if out_path:
            try:
                out_path.unlink(missing_ok=True)
            except Exception:
                pass


def _guide_exact_worker(input_path: Path, output_path: Path, meta_path: Path):
    info = _inspect_gif(input_path)
    frames, durations, loop = _render_source_frames(input_path)
    try:
        whole = (0, 0, info["width"], info["height"])
        data, exact_possible = _encode_rgb_crop(frames, durations, loop, whole, require_exact=True)
        if exact_possible:
            output_path.write_bytes(data)
        meta_path.write_text(json.dumps({"exact_possible": exact_possible}), encoding="utf-8")
    finally:
        _close_frames(frames)


def _guide_exact_subprocess(path: Path) -> tuple[bytes, bool]:
    out_path = None
    meta_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".gif") as out_tmp:
            out_path = Path(out_tmp.name)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".json") as meta_tmp:
            meta_path = Path(meta_tmp.name)
        cmd = _worker_command(
            "_guide-exact-worker",
            str(path),
            str(out_path),
            str(meta_path),
        )
        _run_guide_subprocess(cmd, "Guide exact worker")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        exact_possible = bool(meta.get("exact_possible"))
        data = out_path.read_bytes() if exact_possible else b""
        return data, exact_possible
    finally:
        for tmp in (out_path, meta_path):
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass


def _optimize_palette_search(
    path: Path,
    size: tuple[int, int],
    limit: int,
    *,
    floor_data: bytes | None = None,
    floor_color: int = OPTIMIZE_COLOR_FLOOR,
) -> tuple[bytes, int]:
    """Use the proven palette search, but never discard a known-fitting encode."""
    try:
        data, colors = _guide_palette_subprocess(path, size, limit)
        if len(data) <= limit:
            return data, colors
    except CropError:
        pass

    if floor_data is not None and len(floor_data) <= limit:
        return floor_data, int(floor_color)

    # Last-resort safety for exceptionally long GIFs at the tiny generic floor.
    for colors in (96, 64, 48, 32, 16, 8, 4, 2):
        data = _guide_probe_subprocess(path, size, colors)
        if len(data) <= limit:
            return data, colors
    raise CropError(f"Could not optimize this GIF under {limit:,} bytes.")


def _process_optimize_gif(path: Path, limit: int, info: dict) -> tuple[bytes, dict]:
    """Optimize one GIF under the byte limit without applying Guide dimensions.

    Preserve source timing/aspect ratio. Keep at least a healthy shared palette
    while finding the largest practical resolution; only use a lower palette at
    the tiny safety floor as a last resort.
    """
    source_size = (info["width"], info["height"])
    output_name = "optimized.gif"

    # Optimize means byte optimization, not a forced transform. If the source
    # already fits, keep every pixel/frame exactly and only apply the Steam patch.
    if path.stat().st_size < limit:
        patched = _steam_patch(path.read_bytes())
        result = {
            "mode": "optimize",
            "source_dimensions": list(source_size),
            "working_dimensions": list(source_size),
            "resized": False,
            "resize_reasons": [],
            "resize_steps": 0,
            "frame_count": info["frame_count"],
            "exact": True,
            "exact_reason": None,
            "source_colors": None,
            "sizes": [len(patched)],
            "quality_mode": "original GIF, Steam-patched only",
            "limit": limit,
            "patched": True,
            "output_names": [output_name],
        }
        return _zip_outputs([patched], [output_name]), result

    master_size, resize_reasons = _working_size(*source_size, info["frame_count"])
    resize_steps = 0

    # Near the target, first try a pixel-exact re-encode. Very large files skip
    # this known-losing pass and go straight to the quality search.
    if master_size == source_size and path.stat().st_size <= int(limit * 1.5):
        exact_data, exact_possible = _guide_exact_subprocess(path)
        if exact_possible and len(exact_data) < limit:
            patched = _steam_patch(exact_data)
            result = {
                "mode": "optimize",
                "source_dimensions": list(source_size),
                "working_dimensions": list(source_size),
                "resized": False,
                "resize_reasons": [],
                "resize_steps": 0,
                "frame_count": info["frame_count"],
                "exact": True,
                "exact_reason": None,
                "source_colors": None,
                "sizes": [len(patched)],
                "quality_mode": "pixel-exact lossless optimization",
                "limit": limit,
                "patched": True,
                "output_names": [output_name],
            }
            return _zip_outputs([patched], [output_name]), result
        exact_reason = (
            "Pixel-exact optimization was still too large."
            if exact_possible
            else "Rendered frames cannot be represented pixel-exactly with one GIF palette per frame."
        )
    elif master_size != source_size:
        exact_reason = "Oversized source was reduced by the animation safety budget before optimization."
    else:
        exact_reason = "Source was far above the byte target, so balanced optimization started immediately."

    mw, mh = master_size
    if min(master_size) <= OPTIMIZE_MIN_SIDE:
        floor_size = master_size
    else:
        floor_scale = OPTIMIZE_MIN_SIDE / min(master_size)
        floor_size = (max(1, round(mw * floor_scale)), max(1, round(mh * floor_scale)))

    current_size = master_size
    previous_fail: tuple[int, int] | None = None
    while True:
        # 128 colors is the quality floor found to avoid the obvious skin/gradient
        # posterization seen at 64/96 colors in the real collage regression.
        floor_data = _guide_probe_subprocess(path, current_size, OPTIMIZE_COLOR_FLOOR)
        floor_bytes = len(floor_data)
        if floor_bytes <= limit:
            # One bounded upscale recovers byte-budget headroom after the coarse
            # descent. This is not a magic target dimension; it stays proportional
            # to the source and is bounded by the last known failing size.
            if previous_fail is not None and current_size != previous_fail:
                scale = min(
                    previous_fail[1] / current_size[1],
                    math.sqrt(limit / max(1, floor_bytes)) * 0.99,
                )
                target_h = min(previous_fail[1] - 1, max(current_size[1], round(current_size[1] * scale)))
                target_w = max(1, round(mw * target_h / mh))
                target = (target_w, target_h)
                if target != current_size:
                    target_data = _guide_probe_subprocess(path, target, OPTIMIZE_COLOR_FLOOR)
                    if len(target_data) <= limit:
                        current_size = target
                        floor_data = target_data
                        floor_bytes = len(target_data)
                    else:
                        # One correction is enough; avoid a binary-search ladder.
                        correction = math.sqrt(limit / max(1, len(target_data))) * 0.99
                        corrected_h = max(current_size[1], min(target_h - 1, math.floor(target_h * correction)))
                        corrected = (max(1, round(mw * corrected_h / mh)), corrected_h)
                        if corrected != current_size:
                            corrected_data = _guide_probe_subprocess(path, corrected, OPTIMIZE_COLOR_FLOOR)
                            if len(corrected_data) <= limit:
                                current_size = corrected
                                floor_data = corrected_data
                                floor_bytes = len(corrected_data)
            break

        if current_size == floor_size:
            break
        previous_fail = current_size
        predicted = math.sqrt(limit / max(1, floor_bytes)) * 0.98
        factor = max(0.60, min(0.90, predicted))
        next_h = max(floor_size[1], math.floor(current_size[1] * factor))
        next_w = max(floor_size[0], round(mw * next_h / mh))
        next_size = (next_w, next_h)
        if next_size == current_size:
            next_size = floor_size
        current_size = next_size
        resize_steps += 1

    # Refine only the palette now that resolution is settled. The search keeps
    # the known-fitting encode as a fallback, so Optimize cannot falsely fail.
    final_data, colors = _optimize_palette_search(
        path, current_size, limit, floor_data=floor_data, floor_color=OPTIMIZE_COLOR_FLOOR
    )
    patched = _steam_patch(final_data)
    quality = (
        f"shared {colors}-color at source resolution"
        if current_size == source_size
        else f"resized {current_size[0]}×{current_size[1]}, shared {colors}-color"
    )
    result = {
        "mode": "optimize",
        "source_dimensions": list(source_size),
        "working_dimensions": list(current_size),
        "resized": current_size != source_size,
        "resize_reasons": resize_reasons,
        "resize_steps": resize_steps,
        "frame_count": info["frame_count"],
        "exact": False,
        "exact_reason": exact_reason,
        "source_colors": colors,
        "sizes": [len(patched)],
        "quality_mode": quality,
        "limit": limit,
        "patched": True,
        "output_names": [output_name],
        "optimize_color_floor": OPTIMIZE_COLOR_FLOOR,
    }
    return _zip_outputs([patched], [output_name]), result


def process_gif(path: Path, mode: str, limit: int = STEAM_LIMIT) -> tuple[bytes, dict]:
    if mode not in {"artwork", "workshop", "optimize"}:
        raise CropError(f"Unknown mode: {mode}")
    info = _inspect_gif(path)
    if mode == "optimize":
        if info.get("transparent") and path.stat().st_size >= limit:
            # ponytail: the existing shared-palette optimizer is RGB-only. Fail
            # safely instead of silently replacing transparency; add a dedicated
            # alpha-aware resolution search if a real oversized sample needs it.
            raise CropError(
                "This transparent GIF is already above the byte limit. Crop/frame it first; "
                "Optimize Only will not discard transparency to force a fit."
            )
        return _process_optimize_gif(path, limit, info)

    if info.get("transparent"):
        safe_size, _ = _working_size(info["width"], info["height"], info["frame_count"])
        data, meta = process_framed_gif(
            path, mode, limit, fit="stretch", canvas_override=safe_size,
        )
        meta["transparent"] = True
        meta["quality_mode"] = f"Transparent {meta['quality_mode']}"
        return data, meta

    data, meta = _process_showcase(path, mode, limit, info)
    colors = meta.get("source_colors")
    if meta.get("exact") or not isinstance(colors, int) or colors >= SHOWCASE_COLOR_FLOOR:
        return data, meta

    # A tiny shared palette can preserve FPS while visibly destroying skin,
    # gradients and shading. Reuse the existing framed-GIF path in that rare
    # case: it keeps synchronized crops but is allowed to trade motion for
    # healthy local palettes. If the heavier fallback cannot run, retain the
    # already-valid legacy output rather than turning a quality rescue into a
    # correctness failure.
    try:
        framed_data, framed_meta = _framed_gif_subprocess(path, mode, limit, legacy_colors=colors)
    except CropError:
        return data, meta
    framed_meta = dict(framed_meta)
    framed_meta["legacy_shared_colors"] = colors
    framed_meta["showcase_color_floor"] = SHOWCASE_COLOR_FLOOR
    framed_meta["quality_mode"] = (
        f"{framed_meta.get('quality_mode', 'Framed GIF')} · color-protection fallback "
        f"(legacy shared palette would be {colors} colors)"
    )
    return framed_data, framed_meta


AUTO_SHUTDOWN_GRACE = 5.0
SESSION_PING_INTERVAL = 1.0


def _configure_local_lifecycle(server, enabled: bool, *, grace=AUTO_SHUTDOWN_GRACE, ping_interval=SESSION_PING_INTERVAL):
    server.auto_shutdown = bool(enabled)
    server.lifecycle_lock = threading.Lock()
    server.client_sessions = set()
    server.clients_seen = False
    server.active_jobs = 0
    server.last_client_left = None
    server.shutdown_grace = float(grace)
    server.session_ping_interval = float(ping_interval)
    server.shutdown_requested = threading.Event()


def _server_client_open(server, client_id: str):
    lock = getattr(server, "lifecycle_lock", None)
    if lock is None:
        return
    with lock:
        server.client_sessions.add(client_id)
        server.clients_seen = True
        server.last_client_left = None


def _server_client_close(server, client_id: str):
    lock = getattr(server, "lifecycle_lock", None)
    if lock is None:
        return
    with lock:
        server.client_sessions.discard(client_id)
        if not server.client_sessions:
            server.last_client_left = time.monotonic()


def _server_job_started(server):
    lock = getattr(server, "lifecycle_lock", None)
    if lock is None:
        return
    with lock:
        server.active_jobs += 1


def _server_job_finished(server):
    lock = getattr(server, "lifecycle_lock", None)
    if lock is None:
        return
    with lock:
        server.active_jobs = max(0, server.active_jobs - 1)


def _auto_shutdown_monitor(server):
    stop = getattr(server, "shutdown_requested", None)
    if stop is None:
        return
    while not stop.wait(0.25):
        with server.lifecycle_lock:
            should_stop = (
                server.auto_shutdown
                and server.clients_seen
                and not server.client_sessions
                and server.active_jobs == 0
                and server.last_client_left is not None
                and time.monotonic() - server.last_client_left >= server.shutdown_grace
            )
        if should_stop:
            stop.set()
            server.shutdown()
            return


class Handler(BaseHTTPRequestHandler):
    server_version = f"SteamShowcaseToolkit/{APP_VERSION}"

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {fmt % args}")

    def _send(self, status: int, body: bytes, content_type: str, headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict):
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def _send_file(self, path: Path, content_type: str, headers: dict | None = None):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(path.stat().st_size))
        self.send_header("Cache-Control", "no-store")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        with path.open("rb") as fh:
            while chunk := fh.read(UPLOAD_CHUNK):
                self.wfile.write(chunk)

    def _trusted_local_request(self) -> bool:
        """Reject requests routed to the loopback server through another origin/Host."""
        if not _loopback_host(str(self.server.server_address[0])):
            return True
        raw_host = self.headers.get("Host", "")
        try:
            host = urllib.parse.urlsplit(f"//{raw_host}")
            host_name = host.hostname
            host_port = host.port
        except ValueError:
            return False
        if not _loopback_host(host_name):
            return False
        expected_port = int(self.server.server_address[1])
        if host_port is not None and host_port != expected_port:
            return False
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            parsed = urllib.parse.urlsplit(origin)
            return (
                parsed.scheme in {"http", "https"}
                and _loopback_host(parsed.hostname)
                and parsed.hostname.lower() == host_name.lower()
                and parsed.port == expected_port
            )
        except (AttributeError, ValueError):
            return False

    def _save_collage_project(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        name = qs.get("name", [""])[0]
        if not name.strip():
            return self._json(400, {"error": "Project name is required"})
        overwrite = qs.get("overwrite", ["0"])[0].lower() in {"1", "true", "yes", "on"}
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            return self._json(400, {"error": "Project data is empty"})
        if length > MAX_UPLOAD:
            return self._json(413, {"error": f"Project is larger than the {MAX_UPLOAD // (1024*1024)} MiB local save guard."})
        target = _project_path(name)
        if target.exists() and not overwrite:
            return self._json(409, {"error": "A project with that name already exists", "name": target.name})

        tmp = tempfile.NamedTemporaryFile(delete=False, dir=PROJECTS_DIR, suffix=".tmp")
        remaining = length
        try:
            while remaining:
                chunk = self.rfile.read(min(UPLOAD_CHUNK, remaining))
                if not chunk:
                    raise CropError("Project upload ended early")
                tmp.write(chunk)
                remaining -= len(chunk)
            tmp.close()
            tmp_path = Path(tmp.name)
            _read_project_manifest(tmp_path)
            if overwrite:
                os.replace(tmp_path, target)
            else:
                # Reserve the destination atomically after the upload is validated.
                try:
                    if os.name == "nt":
                        os.rename(tmp_path, target)
                    else:
                        os.link(tmp_path, target)
                        tmp_path.unlink()
                except FileExistsError:
                    tmp_path.unlink(missing_ok=True)
                    return self._json(409, {"error": "A project with that name already exists", "name": target.name})
            return self._json(200, {"ok": True, "name": target.name, "size": target.stat().st_size})
        except CropError as exc:
            tmp.close()
            Path(tmp.name).unlink(missing_ok=True)
            return self._json(400, {"error": str(exc)})
        except Exception:
            tmp.close()
            Path(tmp.name).unlink(missing_ok=True)
            raise

    def _process_collage_pages_gif(self, parsed):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= len(COLLAGE_PAGES_MAGIC) + 4:
            return self._json(400, {"error": "Slideshow page data is empty"})
        if length > MAX_UPLOAD:
            return self._json(413, {"error": f"Slideshow data is larger than the {MAX_UPLOAD // (1024*1024)} MiB local upload guard."})

        if self.rfile.read(len(COLLAGE_PAGES_MAGIC)) != COLLAGE_PAGES_MAGIC:
            return self._json(400, {"error": "Slideshow page data is invalid"})
        raw_len = self.rfile.read(4)
        if len(raw_len) != 4:
            return self._json(400, {"error": "Slideshow page header is truncated"})
        manifest_len = int.from_bytes(raw_len, "little")
        if not 2 <= manifest_len <= COLLAGE_PAGES_MAX_MANIFEST:
            return self._json(400, {"error": "Slideshow page manifest is invalid"})
        raw_manifest = self.rfile.read(manifest_len)
        if len(raw_manifest) != manifest_len:
            return self._json(400, {"error": "Slideshow page manifest is truncated"})
        try:
            manifest = json.loads(raw_manifest.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._json(400, {"error": "Slideshow page manifest is invalid"})
        if not isinstance(manifest, dict):
            return self._json(400, {"error": "Slideshow page manifest is invalid"})
        pages = manifest.get("pages")
        if manifest.get("version") != 1 or not isinstance(pages, list) or not 1 <= len(pages) <= COLLAGE_PAGES_MAX:
            return self._json(400, {"error": "Slideshow pages are invalid"})

        lengths, holds = [], []
        try:
            for page in pages:
                page_len = int(page["length"]); hold = int(page["holdCs"])
                if page_len <= 0 or not 10 <= hold <= 6000:
                    raise ValueError
                lengths.append(page_len); holds.append(hold)
        except (TypeError, ValueError, KeyError):
            return self._json(400, {"error": "Slideshow page metadata is invalid"})
        expected = len(COLLAGE_PAGES_MAGIC) + 4 + manifest_len + sum(lengths)
        if expected != length:
            return self._json(400, {"error": "Slideshow page payload is truncated or malformed"})

        qs = urllib.parse.parse_qs(parsed.query)
        try:
            limit = int(float(qs.get("limit", [str(STEAM_LIMIT)])[0]))
        except (TypeError, ValueError):
            limit = STEAM_LIMIT
        if limit < 100_000:
            return self._json(400, {"error": "Byte limit is unrealistically small"})

        with tempfile.TemporaryDirectory(prefix="sst_pages_upload_") as td:
            paths = []
            try:
                for i, page_len in enumerate(lengths):
                    path = Path(td) / f"page_{i:03d}.png"
                    remaining = page_len
                    with path.open("wb") as fh:
                        while remaining:
                            chunk = self.rfile.read(min(UPLOAD_CHUNK, remaining))
                            if not chunk:
                                raise CropError("Slideshow page upload ended early")
                            fh.write(chunk); remaining -= len(chunk)
                    paths.append(path)
                data, meta = _encode_collage_pages_gif(paths, holds, limit)
                data = _fit_collage_gif(data, min(limit, STEAM_LIMIT))
            except CropError as exc:
                return self._json(400, {"error": str(exc)})

        filename = f"steam_collage_pages_{meta['width']}x{meta['height']}.gif"
        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-SST-Strategy": meta["strategy"],
            "X-SST-Colors": str(meta["colors"]),
            "X-SST-Over-Limit": "0",
            "X-SST-Width": str(meta["width"]),
            "X-SST-Height": str(meta["height"]),
        }
        return self._send(200, data, "image/gif", headers)

    def do_GET(self):
        if not self._trusted_local_request():
            return self._json(403, {"error": "Local Toolkit request rejected from an untrusted Host or browser origin."})
        parsed = urllib.parse.urlparse(self.path)
        rel = parsed.path
        if rel == "/api/collage-projects":
            PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
            projects = []
            for path in PROJECTS_DIR.glob("*.sstcollage"):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                projects.append({"name": path.name, "size": stat.st_size, "modified": stat.st_mtime})
            projects.sort(key=lambda item: (-item["modified"], item["name"].lower()))
            return self._json(200, {"projects": projects})
        if rel == "/api/collage-project":
            name = urllib.parse.parse_qs(parsed.query).get("name", [""])[0]
            if not name.strip():
                return self._json(400, {"error": "Project name is required"})
            path = _project_path(name)
            if not path.is_file():
                return self._json(404, {"error": "Project not found"})
            try:
                _read_project_manifest(path)
            except CropError as exc:
                return self._json(400, {"error": str(exc)})
            quoted = urllib.parse.quote(path.name)
            return self._send_file(
                path,
                "application/x-steam-showcase-collage",
                {"Content-Disposition": f"inline; filename*=UTF-8''{quoted}"},
            )
        if rel == "/api/session":
            if not getattr(self.server, "auto_shutdown", False):
                self.send_response(204)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            client_id = urllib.parse.parse_qs(parsed.query).get("id", [""])[0][:128]
            if not client_id:
                return self._json(400, {"error": "Missing session id"})
            _server_client_open(self.server, client_id)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(b"retry: 1000\n\n")
                self.wfile.flush()
                stop = self.server.shutdown_requested
                while not stop.wait(self.server.session_ping_interval):
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                _server_client_close(self.server, client_id)
            return
        if rel == "/api/health":
            return self._json(200, {"ok": True, "version": APP_VERSION})
        if rel == "/api/update":
            return self._json(200, check_for_update())
        if rel == "/":
            rel = "/index.html"
        target = (WEB_DIR / rel.lstrip("/")).resolve()
        if WEB_DIR not in target.parents and target != WEB_DIR:
            return self._json(404, {"error": "Not found"})
        if not target.is_file():
            return self._json(404, {"error": "Not found"})
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        return self._send(200, target.read_bytes(), ctype)

    def _read_upload(self, parsed, *, noun="media"):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            raise CropError(f"No {noun} uploaded")
        if length > MAX_UPLOAD:
            raise CropError(f"File is larger than the {MAX_UPLOAD // (1024*1024)} MiB local upload guard.")
        qs = urllib.parse.parse_qs(parsed.query)
        filename = qs.get("filename", [""])[0]
        suffix = Path(filename).suffix.lower()
        allowed = {".gif", ".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v"} | STATIC_IMAGE_SUFFIXES
        if suffix not in allowed:
            content_type = (self.headers.get("Content-Type") or "").lower()
            if content_type.startswith("image/"):
                suffix = ".png"
            else:
                suffix = ".mp4"
        free = shutil.disk_usage(tempfile.gettempdir()).free
        if length > max(0, free - 256 * 1024 * 1024):
            raise CropError("Not enough temporary disk space for this local media file.")

        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        remaining = length
        try:
            while remaining:
                chunk = self.rfile.read(min(UPLOAD_CHUNK, remaining))
                if not chunk:
                    raise CropError("Upload ended before the complete local file was received.")
                tmp.write(chunk)
                remaining -= len(chunk)
            tmp.close()
        except Exception:
            tmp.close()
            Path(tmp.name).unlink(missing_ok=True)
            raise
        return Path(tmp.name), qs, suffix

    @staticmethod
    def _qfloat(qs, name, default=0.0):
        try:
            value = float(qs.get(name, [str(default)])[0])
        except (TypeError, ValueError):
            raise CropError(f"{name} must be a finite number.") from None
        if not math.isfinite(value):
            raise CropError(f"{name} must be a finite number.")
        return value

    @staticmethod
    def _qint(qs, name, default=0):
        return int(Handler._qfloat(qs, name, default))

    def do_POST(self):
        if not self._trusted_local_request():
            return self._json(403, {"error": "Local Toolkit request rejected from an untrusted Host or browser origin."})
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in {"/api/collage-project", "/api/collage-pages-gif"}:
            _server_job_started(self.server)
            try:
                if parsed.path == "/api/collage-project":
                    return self._save_collage_project(parsed)
                return self._process_collage_pages_gif(parsed)
            finally:
                _server_job_finished(self.server)
        if parsed.path not in {"/api/process", "/api/probe", "/api/best-loop", "/api/video-preview", "/api/collage-fit-gif"}:
            return self._json(404, {"error": "Not found"})

        _server_job_started(self.server)
        tmp_path = None
        try:
            tmp_path, qs, suffix = self._read_upload(parsed)

            if parsed.path == "/api/video-preview":
                with tempfile.TemporaryDirectory(prefix="sst_preview_") as folder:
                    preview = Path(folder) / "preview.mp4"
                    _make_video_preview(tmp_path, preview)
                    return self._send_file(preview, "video/mp4")

            if parsed.path == "/api/collage-fit-gif":
                if suffix != ".gif" or tmp_path.stat().st_size > 10_000_000:
                    raise CropError("This collage GIF is too large to optimize safely. Reduce its height or shorten the animation.")
                return self._send(200, _fit_collage_gif(tmp_path.read_bytes()), "image/gif")

            if parsed.path == "/api/probe":
                info = _probe_static_image(tmp_path) if suffix in STATIC_IMAGE_SUFFIXES else probe_media(tmp_path)
                info["filename"] = qs.get("filename", [""])[0]
                return self._json(200, info)

            if parsed.path == "/api/best-loop":
                start = self._qfloat(qs, "start", 0.0)
                end = self._qfloat(qs, "end", 0.0)
                if end <= start:
                    info = probe_media(tmp_path)
                    end = float(info.get("duration") or 0.0)
                return self._json(200, find_best_loop(tmp_path, start, end))

            mode = qs.get("mode", ["workshop"])[0]
            delivery = qs.get("delivery", ["zip"])[0]
            if delivery not in {"folder", "zip"}:
                return self._json(400, {"error": "Invalid export destination"})
            limit = self._qint(qs, "limit", STEAM_LIMIT)
            if limit < 100_000:
                return self._json(400, {"error": "Byte limit is unrealistically small"})
            if mode not in {"artwork", "workshop", "single", "optimize", "guide_long", "guide_square"}:
                return self._json(400, {"error": "Invalid mode"})

            if self._qfloat(qs, "loop_blend", 0.0) and (suffix == ".gif" or suffix in STATIC_IMAGE_SUFFIXES):
                raise CropError("Smooth loop transition currently requires a video source.")

            engine = qs.get("engine", ["auto"])[0]
            color = qs.get("tint_color", ["#ff8acb"])[0]
            strength = self._qfloat(qs, "tint_strength", 0)
            tint = tint_channels(color, strength)
            if suffix == ".gif" and tint != (1, 0, 0, 0):
                tint_gif_file(tmp_path, tint)
            # Preserve the v2 GIF path when the user has not asked for framing,
            # trimming or FPS conversion. This keeps the exact Zelda regression
            # behavior instead of needlessly re-encoding an already-good GIF.
            # Guide framing modes are inherently transforms, so they always use
            # the media engine. Optimize Only keeps the exact-first Pillow GIF
            # path, but has its own source-proportional optimization policy.
            legacy_can_fill = True
            if suffix == ".gif" and mode in {"artwork", "workshop"}:
                gif_info = _inspect_gif(tmp_path)
                required_width = 613 if mode == "artwork" else 632
                legacy_can_fill = int(gif_info["width"]) >= required_width

            use_legacy = (
                suffix == ".gif"
                and engine in {"auto", "legacy"}
                and mode in {"artwork", "workshop", "optimize"}
                and legacy_can_fill
                and not _gif_transform_requested(
                    height=self._qfloat(qs, "height"), fit=qs.get("fit", ["cover"])[0],
                    zoom=self._qfloat(qs, "zoom", 1), panx=self._qfloat(qs, "panx"), pany=self._qfloat(qs, "pany"),
                    start=self._qfloat(qs, "start"), end=self._qfloat(qs, "end"), fps=self._qfloat(qs, "fps"),
                    loop_blend=self._qfloat(qs, "loop_blend"))
            )
            if use_legacy:
                zip_data, meta = _legacy_gif_subprocess(tmp_path, mode, limit)
                meta["engine"] = "Pillow exact-first GIF engine" if meta.get("engine") is None else meta["engine"]
            elif suffix in STATIC_IMAGE_SUFFIXES:
                zip_data, meta = process_static_image(
                    tmp_path, mode, limit,
                    frame_height=self._qint(qs, "height", 0),
                    fit=qs.get("fit", ["cover"])[0],
                    zoom=self._qfloat(qs, "zoom", 1.0),
                    pan_x=self._qfloat(qs, "panx", 0.0),
                    pan_y=self._qfloat(qs, "pany", 0.0),
                    tint=(1, 0, 0, 0) if suffix == ".gif" else tint,
                )
            elif (
                suffix == ".gif"
                and mode in {"artwork", "workshop", "single", "guide_long", "guide_square"}
                and not any(key in qs for key in ("start", "end", "fps"))
            ):
                gif_info = _inspect_gif(tmp_path)
                gif_canvas = _canvas_start_size(
                    gif_info, mode, self._qint(qs, "height", 0), qs.get("fit", ["cover"])[0]
                )
                if gif_canvas[0] * gif_canvas[1] * gif_info["frame_count"] <= FRAME_PIXEL_BUDGET:
                    zip_data, meta = _framed_gif_subprocess(
                        tmp_path, mode, limit,
                        frame_height=self._qint(qs, "height", 0),
                        fit=qs.get("fit", ["cover"])[0],
                        zoom=self._qfloat(qs, "zoom", 1.0),
                        pan_x=self._qfloat(qs, "panx", 0.0),
                        pan_y=self._qfloat(qs, "pany", 0.0),
                    )
                else:
                    if gif_info.get("transparent"):
                        raise CropError(
                            "This transparent GIF is too large for safe in-memory framing; "
                            "lower the frame height instead of discarding transparency."
                        )
                    zip_data, meta = process_media(
                        tmp_path, mode, limit,
                        frame_height=self._qint(qs, "height", 0),
                        fit=qs.get("fit", ["cover"])[0],
                        zoom=self._qfloat(qs, "zoom", 1.0),
                        pan_x=self._qfloat(qs, "panx", 0.0),
                        pan_y=self._qfloat(qs, "pany", 0.0),
                        tint=(1, 0, 0, 0) if suffix == ".gif" else tint,
                        adaptive_fps=qs.get("adaptive", ["0"])[0].lower() in {"1", "true", "yes", "on"},
                    )
            else:
                if suffix == ".gif" and _inspect_gif(tmp_path).get("transparent"):
                    raise CropError("Timing conversion of transparent GIFs is not supported safely; keep their original timing.")
                zip_data, meta = process_media(
                    tmp_path, mode, limit,
                    frame_height=self._qint(qs, "height", 0),
                    fit=qs.get("fit", ["cover"])[0],
                    zoom=self._qfloat(qs, "zoom", 1.0),
                    pan_x=self._qfloat(qs, "panx", 0.0),
                    pan_y=self._qfloat(qs, "pany", 0.0),
                    tint=(1, 0, 0, 0) if suffix == ".gif" else tint,
                    start=self._qfloat(qs, "start", 0.0),
                    end=self._qfloat(qs, "end", 0.0),
                    fps=self._qfloat(qs, "fps", 0.0),
                    loop_blend=self._qfloat(qs, "loop_blend", 0.0),
                    adaptive_fps=(
                        qs.get("adaptive", ["0"])[0].lower() in {"1", "true", "yes", "on"}
                        or (suffix == ".gif" and mode in {"guide_long", "guide_square"})
                    ),
                )
            source_name = qs.get("filename", [""])[0]
            if tint != (1, 0, 0, 0):
                meta.update(tint_color=color, tint_strength=strength)
                meta["quality_mode"] = meta["quality_mode"].replace("original GIF, Steam-patched only", "GIF palettes tinted; animation unchanged") + f" · {strength:g}% tint"
            if mode == "optimize":
                zip_data, meta = _rename_optimize_output(zip_data, meta, source_name)
            if delivery == "folder":
                folder, opened = _save_export_folder(zip_data, source_name, mode)
                return self._json(200, {"meta": meta, "folder": str(folder), "folder_opened": opened})
            filename = _download_zip_name(source_name, mode)
            headers = {
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Crop-Meta": urllib.parse.quote(json.dumps(meta, separators=(",", ":"))),
            }
            return self._send(200, zip_data, "application/zip", headers)
        except (CropError, MediaError) as exc:
            return self._json(422, {"error": str(exc)})
        except Exception as exc:
            return self._json(500, {"error": f"Unexpected processing error: {exc}"})
        finally:
            if tmp_path:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
            _server_job_finished(self.server)

    def do_DELETE(self):
        if not self._trusted_local_request():
            return self._json(403, {"error": "Local Toolkit request rejected from an untrusted Host or browser origin."})
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/collage-project":
            return self._json(404, {"error": "Not found"})
        name = urllib.parse.parse_qs(parsed.query).get("name", [""])[0]
        if not name.strip():
            return self._json(400, {"error": "Project name is required"})
        path = _project_path(name)
        if not path.is_file():
            return self._json(404, {"error": "Project not found"})
        try:
            path.unlink()
        except OSError as exc:
            return self._json(500, {"error": f"Could not delete project: {exc}"})
        return self._json(200, {"ok": True, "name": path.name})


def run_server(host: str, port: int, open_browser: bool):
    _migrate_projects()
    server = ThreadingHTTPServer((host, port), Handler)
    auto_shutdown = open_browser and host in {"127.0.0.1", "localhost", "::1"}
    _configure_local_lifecycle(server, auto_shutdown)
    if auto_shutdown:
        threading.Thread(target=_auto_shutdown_monitor, args=(server,), daemon=True).start()
    url = f"http://{host}:{server.server_address[1]}/"
    print(f"Steam Showcase Toolkit running at {url}")
    print("Close the last Toolkit browser tab/window to stop it automatically.")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown_requested.set()
        server.server_close()


def cli_process(args):
    tint = tint_channels(getattr(args, "tint_color", "#ff8acb"), getattr(args, "tint_strength", 0))
    if Path(args.input).suffix.lower() == ".gif" and tint != (1, 0, 0, 0):
        original = Path(args.input)
        with tempfile.TemporaryDirectory(prefix="steam-tint-") as td:
            source = Path(td) / original.name
            shutil.copyfile(original, source)
            tint_gif_file(source, tint)
            copied = argparse.Namespace(**vars(args))
            copied.input = str(source)
            copied.output = args.output or str(original.with_name(f"{original.stem}_{args.mode}_steam_ready.zip"))
            return _cli_process(copied, tint)
    return _cli_process(args, tint)


def _cli_process(args, tint):
    source = Path(args.input)
    suffix = source.suffix.lower()
    if getattr(args, "loop_blend", 0.0) and (suffix == ".gif" or suffix in STATIC_IMAGE_SUFFIXES):
        raise CropError("Smooth loop transition currently requires a video source.")
    legacy_can_fill = True
    if suffix == ".gif" and args.mode in {"artwork", "workshop"}:
        info = _inspect_gif(source)
        legacy_can_fill = info["width"] >= (613 if args.mode == "artwork" else 632)
    if (
        suffix == ".gif"
        and not getattr(args, "media", False)
        and args.mode in {"artwork", "workshop", "optimize"}
        and legacy_can_fill
        and not _gif_transform_requested(
            height=getattr(args, "height", 0), fit=getattr(args, "fit", "cover"),
            zoom=getattr(args, "zoom", 1), panx=getattr(args, "panx", 0), pany=getattr(args, "pany", 0),
            start=getattr(args, "start", 0), end=getattr(args, "end", 0), fps=getattr(args, "fps", 0),
            loop_blend=getattr(args, "loop_blend", 0))
    ):
        zip_data, meta = process_gif(source, args.mode, args.limit)
        meta["engine"] = "Pillow exact-first GIF engine"
    elif suffix in STATIC_IMAGE_SUFFIXES:
        zip_data, meta = process_static_image(
            source, args.mode, args.limit,
            frame_height=getattr(args, "height", 0),
            fit=getattr(args, "fit", "cover"),
            zoom=getattr(args, "zoom", 1.0),
            pan_x=getattr(args, "panx", 0.0),
            pan_y=getattr(args, "pany", 0.0),
            tint=(1, 0, 0, 0) if suffix == ".gif" else tint,
        )
    elif (
        suffix == ".gif"
        and args.mode in {"artwork", "workshop", "single", "guide_long", "guide_square"}
        and not any(abs(float(getattr(args, key, 0.0) or 0.0)) > 1e-9 for key in ("start", "end", "fps"))
    ):
        gif_info = _inspect_gif(source)
        gif_canvas = _canvas_start_size(
            gif_info, args.mode, getattr(args, "height", 0), getattr(args, "fit", "cover")
        )
        if gif_canvas[0] * gif_canvas[1] * gif_info["frame_count"] <= FRAME_PIXEL_BUDGET:
            zip_data, meta = _framed_gif_subprocess(
                source, args.mode, args.limit,
                frame_height=getattr(args, "height", 0),
                fit=getattr(args, "fit", "cover"),
                zoom=getattr(args, "zoom", 1.0),
                pan_x=getattr(args, "panx", 0.0),
                pan_y=getattr(args, "pany", 0.0),
            )
        else:
            if gif_info.get("transparent"):
                raise CropError(
                    "This transparent GIF is too large for safe in-memory framing; "
                    "lower the frame height instead of discarding transparency."
                )
            zip_data, meta = process_media(
                source, args.mode, args.limit,
                frame_height=getattr(args, "height", 0),
                fit=getattr(args, "fit", "cover"),
                zoom=getattr(args, "zoom", 1.0),
                pan_x=getattr(args, "panx", 0.0),
                pan_y=getattr(args, "pany", 0.0),
                tint=(1, 0, 0, 0) if suffix == ".gif" else tint,
                adaptive_fps=getattr(args, "adaptive_fps", False),
            )
    else:
        if suffix == ".gif" and _inspect_gif(source).get("transparent"):
            raise CropError("Timing conversion of transparent GIFs is not supported safely; keep their original timing.")
        zip_data, meta = process_media(
            source, args.mode, args.limit,
            frame_height=getattr(args, "height", 0),
            fit=getattr(args, "fit", "cover"),
            zoom=getattr(args, "zoom", 1.0),
            pan_x=getattr(args, "panx", 0.0),
            pan_y=getattr(args, "pany", 0.0),
            tint=(1, 0, 0, 0) if suffix == ".gif" else tint,
            start=getattr(args, "start", 0.0),
            end=getattr(args, "end", 0.0),
            fps=getattr(args, "fps", 0.0),
            loop_blend=getattr(args, "loop_blend", 0.0),
            adaptive_fps=getattr(args, "adaptive_fps", False),
        )
    if args.mode == "optimize":
        zip_data, meta = _rename_optimize_output(zip_data, meta, source.name)
    if tint != (1, 0, 0, 0):
        meta.update(tint_color=args.tint_color, tint_strength=args.tint_strength)
        meta["quality_mode"] = meta["quality_mode"].replace("original GIF, Steam-patched only", "GIF palettes tinted; animation unchanged") + f" · {args.tint_strength:g}% tint"
    output = Path(args.output) if args.output else source.with_name(
        f"{source.stem}_{args.mode}_steam_ready.zip"
    )
    output.write_bytes(zip_data)
    print(json.dumps(meta, indent=2))
    print(f"Wrote {output}")


def cli_legacy_gif_worker(args):
    _legacy_gif_worker(Path(args.input), args.mode, args.limit, Path(args.output), Path(args.meta))


def cli_framed_gif_worker(args):
    _framed_gif_worker(
        Path(args.input), args.mode, args.limit, args.height, args.fit,
        args.zoom, args.panx, args.pany, Path(args.output), Path(args.meta), args.legacy_colors,
    )


def cli_guide_worker(args):
    _guide_worker(
        Path(args.input),
        (args.width, args.height),
        args.limit,
        Path(args.output),
        Path(args.meta),
    )


def cli_guide_probe_worker(args):
    _guide_probe_worker(
        Path(args.input),
        (args.width, args.height),
        args.colors,
        Path(args.output),
    )


def cli_guide_exact_worker(args):
    _guide_exact_worker(Path(args.input), Path(args.output), Path(args.meta))


def main():
    parser = argparse.ArgumentParser(
        description="Steam Artwork/Workshop/Guide cropper and GIF optimizer"
    )
    sub = parser.add_subparsers(dest="cmd")

    serve = sub.add_parser("serve", help="Start the local browser UI")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=4312)
    serve.add_argument("--no-browser", action="store_true")

    cli = sub.add_parser("process", aliases=["crop"], help="Process one GIF, image, or video from the command line")
    cli.add_argument("input")
    cli.add_argument("--mode", choices=["artwork", "workshop", "single", "guide_long", "guide_square", "optimize"], default="workshop")
    cli.add_argument("--limit", type=int, default=STEAM_LIMIT)
    cli.add_argument("--output")
    cli.add_argument("--media", action="store_true", help="Use FFmpeg media/framing engine even for GIF input")
    cli.add_argument("--height", type=int, default=0, help="Artwork/Workshop canvas height; guide modes use their fixed profile aspect")
    cli.add_argument("--fit", choices=["cover", "contain", "stretch"], default="cover")
    cli.add_argument("--zoom", type=float, default=1.0)
    cli.add_argument("--panx", type=float, default=0.0)
    cli.add_argument("--pany", type=float, default=0.0)
    cli.add_argument("--tint-color", default="#ff8acb", help="Tint color as #RRGGBB")
    cli.add_argument("--tint-strength", type=float, default=0, help="Tint strength, 0 to 100 percent (0 disables)")
    cli.add_argument("--start", type=float, default=0.0)
    cli.add_argument("--end", type=float, default=0.0)
    cli.add_argument("--fps", type=float, default=0.0)
    cli.add_argument("--loop-blend", type=float, default=0.0, help="Video loop crossfade in seconds (0 disables; up to 1 second)")
    cli.add_argument("--adaptive-fps", action="store_true", help="Allow FPS to step down only when needed to protect color quality")

    legacy_worker = sub.add_parser("_legacy-gif-worker", help=argparse.SUPPRESS)
    legacy_worker.add_argument("input")
    legacy_worker.add_argument("mode", choices=["artwork", "workshop", "optimize"])
    legacy_worker.add_argument("limit", type=int)
    legacy_worker.add_argument("output")
    legacy_worker.add_argument("meta")

    framed_worker = sub.add_parser("_framed-gif-worker", help=argparse.SUPPRESS)
    framed_worker.add_argument("input")
    framed_worker.add_argument("mode", choices=["artwork", "workshop", "single", "guide_long", "guide_square"])
    framed_worker.add_argument("limit", type=int)
    framed_worker.add_argument("height", type=int)
    framed_worker.add_argument("fit", choices=["cover", "contain", "stretch"])
    framed_worker.add_argument("zoom", type=float)
    framed_worker.add_argument("panx", type=float)
    framed_worker.add_argument("pany", type=float)
    framed_worker.add_argument("output")
    framed_worker.add_argument("meta")
    framed_worker.add_argument("--legacy-colors", type=int, default=0)

    worker = sub.add_parser("_guide-worker", help=argparse.SUPPRESS)
    worker.add_argument("input")
    worker.add_argument("width", type=int)
    worker.add_argument("height", type=int)
    worker.add_argument("limit", type=int)
    worker.add_argument("output")
    worker.add_argument("meta")

    probe_worker = sub.add_parser("_guide-probe-worker", help=argparse.SUPPRESS)
    probe_worker.add_argument("input")
    probe_worker.add_argument("width", type=int)
    probe_worker.add_argument("height", type=int)
    probe_worker.add_argument("colors", type=int)
    probe_worker.add_argument("output")

    exact_worker = sub.add_parser("_guide-exact-worker", help=argparse.SUPPRESS)
    exact_worker.add_argument("input")
    exact_worker.add_argument("output")
    exact_worker.add_argument("meta")

    args = parser.parse_args()
    if args.cmd in {"process", "crop"}:
        cli_process(args)
    elif args.cmd == "_legacy-gif-worker":
        cli_legacy_gif_worker(args)
    elif args.cmd == "_framed-gif-worker":
        cli_framed_gif_worker(args)
    elif args.cmd == "_guide-worker":
        cli_guide_worker(args)
    elif args.cmd == "_guide-probe-worker":
        cli_guide_probe_worker(args)
    elif args.cmd == "_guide-exact-worker":
        cli_guide_exact_worker(args)
    else:
        run_server(
            getattr(args, "host", "127.0.0.1"),
            getattr(args, "port", 4312),
            not getattr(args, "no_browser", False),
        )


if __name__ == "__main__":
    main()
