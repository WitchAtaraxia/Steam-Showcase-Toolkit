from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import mmap
import os
from pathlib import Path
import re

import shutil
import subprocess
import tempfile
import zipfile

try:
    import imageio_ffmpeg
except Exception:  # pragma: no cover - launcher installs it
    imageio_ffmpeg = None

STEAM_LIMIT = 5 * 1024 * 1024
LARGE_DIMENSION_TRIGGER = 1000
GUIDE_PREFERRED_HEIGHT = 275
OPTIMIZE_MIN_SIDE = 64
GUIDE_LONG_DISPLAY = (160, 275)
GUIDE_SQUARE_DISPLAY = (160, 160)
GUIDE_RENDER_SCALE = 2
SINGLE_RESIZABLE_MODES = {"optimize", "guide_long", "guide_square"}
GUIDE_CROP_MODES = {"guide_long", "guide_square"}
ADAPTIVE_FRAME_LIMIT = 180  # quality-first per-frame palette attempt for short clips
GUIDE_ADAPTIVE_FRAME_LIMIT = 300  # guide canvases are small; preserve local colors on longer GIFs/clips when practical
ADAPTIVE_COLOR_FLOOR = 160   # below this, a healthy shared palette is usually the cleaner trade
ADAPTIVE_NEAR_FIT_RATIO = 1.25  # only palette-search local frames when 256 colors is already close
PROTECT_COLOR_TARGET = 192  # flesh gradients often band below this even with per-frame palettes
PROTECT_SHARED_FLOOR = 176  # reject visibly flattened flesh-heavy Artwork shared palettes
PROTECT_LOCAL_PIXEL_FRAME_BUDGET = 30_000_000
WORKSHOP_LOCAL_PIXEL_FRAME_BUDGET = 50_000_000
GIF_MAX_FPS = 50.0  # ponytail: GIF delays are centiseconds; >50 FPS needs 10 ms frames that browsers may clamp
SQUARE_PIXEL_FILTER = "scale=w='max(1,round(iw*sar))':h=ih:flags=lanczos,setsar=1"
GUIDE_VIDEO_PIXEL_FRAME_BUDGET = 30_000_000  # avoid obviously wasteful long-video probe sizes


class MediaError(RuntimeError):
    pass


def tint_channels(color: str = "#ff8acb", strength: float = 0) -> tuple[float, float, float, float]:
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise MediaError("Tint color must be a six-digit hex color, such as #ff8acb.")
    validate_media_options(tint_strength=strength)
    if not 0 <= strength <= 100:
        raise MediaError("Tint strength must be between 0 and 100 percent.")
    return (1 - strength / 100, *(strength / 100 * int(color[i:i+2], 16) / 255 for i in (1, 3, 5)))


def _tint_filter(tint: tuple[float, float, float, float]) -> str:
    if len(tint) != 4 or any(not math.isfinite(v) or not 0 <= v <= 1 for v in tint):
        raise MediaError("Tint channels must be four finite values between 0 and 1.")
    if tint == (1, 0, 0, 0):
        return ""
    return ",format=rgb24,lutrgb=" + ":".join(f"{channel}='val*{tint[0]:.9f}+{offset*255:.9f}'" for channel, offset in zip("rgb", tint[1:]))


def tint_gif(data: bytearray | mmap.mmap, tint: tuple[float, float, float, float]) -> None:
    """Change only GIF color tables, preserving compressed frames, timing and transparency."""
    _tint_filter(tint)
    if tint == (1, 0, 0, 0):
        return
    if len(data) < 13 or data[:6] not in (b"GIF87a", b"GIF89a"):
        raise MediaError("Invalid GIF header.")
    pos = 13

    def palette(packed):
        nonlocal pos
        if packed & 128:
            size = 3 * (2 ** ((packed & 7) + 1))
            if pos + size > len(data):
                raise MediaError("Truncated GIF color table.")
            for i in range(size):
                data[pos+i] = min(255, math.floor(data[pos+i] * tint[0] + 255 * tint[1+i % 3] + 0.5))
            pos += size

    palette(data[10])
    while pos < len(data):
        marker = data[pos]
        pos += 1
        if marker == 0x3b or (marker == 0x21 and pos == len(data)):
            return  # Steam uploads may replace the trailer with 0x21.
        if marker == 0x2c:
            if pos + 9 >= len(data):
                raise MediaError("Truncated GIF image descriptor.")
            packed = data[pos+8]
            pos += 9
            palette(packed)
            pos += 1  # LZW code size; the following image sub-blocks stay untouched.
        elif marker == 0x21:
            pos += 1  # Extension label; its contents are sub-blocks too.
        else:
            raise MediaError("Invalid GIF block.")
        while pos < len(data):
            size = data[pos]
            pos += 1
            if not size:
                break
            pos += size
        if pos > len(data):
            raise MediaError("Truncated GIF block.")
    raise MediaError("Missing GIF trailer.")


def tint_gif_file(path: Path, tint: tuple[float, float, float, float]) -> None:
    # Map the disposable copy so a large GIF never needs several full in-memory copies.
    if path.stat().st_size < 13:
        raise MediaError("Invalid GIF header.")
    with path.open("r+b") as file, mmap.mmap(file.fileno(), 0) as data:
        tint_gif(data, tint)


def validate_media_options(**values) -> None:
    for name, value in values.items():
        try:
            finite = math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            finite = False
        if not finite:
            raise MediaError(f"{name} must be a finite number.")
    if "frame_height" in values and not 0 <= values["frame_height"] <= 65535:
        raise MediaError("Frame height must be between 0 (Auto) and 65,535 pixels.")


def _checked_canvas(width: int, height: int) -> tuple[int, int]:
    if not 1 <= width <= 65535 or not 1 <= height <= 65535 or width * height > 16_000_000:
        raise MediaError("Output canvas is too large; use at most 16 million pixels and 65,535 pixels per side.")
    return width, height


def _explicit_color_matrix(text: str) -> str | None:
    """Read the matrix field without confusing it with primaries/transfer."""
    aliases = {
        "bt709": "bt709",
        "smpte170m": "bt601",
        "bt470bg": "bt601",
        "bt601": "bt601",
        "smpte240m": "smpte240m",
    }
    for match in re.finditer(
        r"\b(?:yuv[a-z0-9]*|nv12|p010[a-z0-9]*|p016[a-z0-9]*)\(([^)]*)\)",
        text.lower(),
    ):
        # FFmpeg prints: range, matrix/primaries/transfer, scan mode. The
        # matrix is the first slash-delimited value in that middle field.
        for field in match.group(1).split(","):
            tag = field.strip().split("/", 1)[0]
            if tag in aliases:
                return aliases[tag]
    return None


def ffmpeg_exe() -> str:
    if imageio_ffmpeg is not None:
        try:
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pass
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise MediaError("FFmpeg is unavailable. Run the launcher once so imageio-ffmpeg can be installed.")


def _video_metadata_text(path: Path) -> str:
    try:
        completed = subprocess.run(
            [ffmpeg_exe(), "-hide_banner", "-i", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=False,
        )
        return completed.stderr.decode("utf-8", "replace").lower()
    except Exception:
        return ""


def _validate_video_color_and_pixels(text: str) -> None:
    video_text = "\n".join(line.lower() for line in text.splitlines() if "video:" in line.lower())
    if any(tag in video_text for tag in ("bt2020", "smpte2084", "arib-std-b67")):
        raise MediaError("HDR/BT.2020 video is not supported safely; convert or export it to SDR BT.709 first.")


def _detect_color_matrix(
    path: Path, width: int, height: int, pix_fmt: str, metadata_text: str | None = None,
) -> tuple[str | None, str]:
    """Choose the YUV->RGB matrix used for video framing.

    A surprising number of web MP4s omit matrix metadata. FFmpeg can then fall
    back to SD-style BT.601 even for 1080p material, which visibly desaturates
    reds/skin tones when converted to GIF. Respect explicit metadata when we can
    see it; otherwise use the standard HD heuristic (>=720p -> BT.709). GIF/RGB
    inputs skip the override entirely.
    """
    pf = (pix_fmt or "").lower()
    if not any(token in pf for token in ("yuv", "nv12", "p010", "p016")):
        return None, "rgb/paletted source"
    text = metadata_text if metadata_text is not None else _video_metadata_text(path)
    explicit_matrix = _explicit_color_matrix(text)
    if explicit_matrix == "bt709":
        return "bt709", "explicit BT.709 metadata"
    if explicit_matrix == "bt601":
        return "bt601", "explicit BT.601-family metadata"
    if explicit_matrix == "smpte240m":
        return "smpte240m", "explicit SMPTE-240M metadata"
    if width >= 1280 or height >= 720:
        return "bt709", "HD source without matrix metadata; using BT.709"
    return "bt601", "SD source without matrix metadata; using BT.601"


def _video_track_end(path: Path, container_duration: float) -> float:
    """Read timestamps from video packets without decoding the video or audio."""
    try:
        with tempfile.TemporaryFile() as timestamps:
            subprocess.run(
                [ffmpeg_exe(), "-v", "error", "-i", str(path), "-map", "0:v:0",
                 "-c", "copy", "-f", "framecrc", "-"],
                stdout=timestamps, stderr=subprocess.DEVNULL, check=True, timeout=25,
            )
            timestamps.seek(0)
            time_base = 0
            last_end = 0
            for line in timestamps:
                if line.startswith(b"#tb 0:"):
                    num, den = map(int, line.split(b":", 1)[1].split(b"/"))
                    time_base = num / den
                elif not line.startswith(b"#"):
                    _, _, pts, duration, *_ = line.split(b",", 4)
                    last_end = max(last_end, int(pts) + int(duration))
            return min(container_duration, last_end * time_base) if last_end and time_base else container_duration
    except (OSError, ValueError, ZeroDivisionError, subprocess.SubprocessError):
        return container_duration


def probe_media(path: Path) -> dict:
    if imageio_ffmpeg is None:
        raise MediaError("imageio-ffmpeg is not installed.")
    try:
        reader = imageio_ffmpeg.read_frames(str(path), pix_fmt="rgb24", output_params=["-vf", SQUARE_PIXEL_FILTER])
        meta = next(reader)
        reader.close()
    except Exception as exc:
        raise MediaError(f"Could not read media: {exc}") from exc
    w, h = meta.get("size") or meta.get("source_size") or (0, 0)
    if not w or not h:
        raise MediaError("Could not determine media dimensions.")
    fps = float(meta.get("fps") or 0.0)
    duration = float(meta.get("duration") or 0.0)
    pix_fmt = str(meta.get("pix_fmt") or "")
    metadata_text = _video_metadata_text(path)
    _validate_video_color_and_pixels(metadata_text)
    if duration and re.search(r"^\s*Stream #.*\bAudio:", metadata_text, re.MULTILINE | re.IGNORECASE):
        duration = _video_track_end(path, duration)
    matrix, matrix_reason = _detect_color_matrix(path, int(w), int(h), pix_fmt, metadata_text)
    return {
        "width": int(w),
        "height": int(h),
        "fps": fps,
        "duration": duration,
        "codec": str(meta.get("codec") or ""),
        "pix_fmt": pix_fmt,
        "color_matrix": matrix,
        "color_matrix_reason": matrix_reason,
    }


def artwork_geometry(width: int, height: int) -> dict:
    steam_height = math.floor((height * 613) / width)
    if steam_height <= 0:
        raise MediaError("Image is too wide for Artwork Showcase geometry.")
    big = math.floor((height * 508) / steam_height)
    small = math.floor((height * 102) / steam_height)
    for _ in range(max(width * 2, 1000)):
        if big <= 0 or small <= 0:
            raise MediaError("Image is too small for Artwork Showcase geometry.")
        big_h = round(height * min(506, big) / big)
        small_h = round(height * min(100, small) / small)
        if big_h == small_h:
            break
        if big_h > small_h:
            big += 1
            small -= 1
        else:
            big -= 1
    else:
        raise MediaError("Could not resolve Artwork Showcase crop geometry.")
    if big + small > width:
        raise MediaError("Image is too narrow for Artwork Showcase geometry.")
    left = width - small
    return {
        "boxes": [(0, 0, big, height), (left, 0, width, height)],
        "gap": max(0, left - big),
        "big_width": big,
        "small_width": small,
    }


def workshop_geometry(width: int, height: int) -> dict:
    slice_width = round(123 * width / 632)
    gap = round((width - slice_width * 5) / 4)
    step = slice_width + gap
    xs = [0, step, step * 2, step * 3, width - slice_width]
    boxes = [(x, 0, x + slice_width, height) for x in xs]
    if slice_width <= 0 or any(x < 0 or x + slice_width > width for x in xs):
        raise MediaError("Image is too narrow for Workshop Showcase geometry.")
    return {"boxes": boxes, "gap": gap, "slice_width": slice_width, "offsets": xs}


def geometry_for(mode: str, width: int, height: int) -> dict:
    if mode == "artwork":
        return artwork_geometry(width, height)
    if mode == "workshop":
        return workshop_geometry(width, height)
    if mode in {"optimize", "single", "guide_long", "guide_square"}:
        return {"boxes": [(0, 0, width, height)], "gap": 0}
    raise MediaError(f"Unknown mode: {mode}")


def _steam_patch(data: bytes) -> bytes:
    if not data:
        return data
    # Same compatibility patch used by the p1ayer workflow: replace the GIF
    # trailer 0x3B with extension introducer 0x21. If a tool emitted something
    # else, leave all preceding bytes untouched and still use the Steam ending.
    return data[:-1] + b"\x21"


def _zip_outputs(outputs: list[bytes], names: list[str]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in zip(names, outputs):
            zf.writestr(name, data)
    return out.getvalue()


def _run(command: list[str], timeout: int = 240) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise MediaError("FFmpeg pass timed out. Trim the clip or lower the output height/FPS.") from exc
    except subprocess.CalledProcessError as exc:
        message = exc.stderr.decode("utf-8", "replace")[-1800:] if exc.stderr else str(exc)
        raise MediaError(f"FFmpeg failed: {message}") from exc



def _loop_yuv_distance(a: bytes, b: bytes, size: int, y_step: int = 4, chroma_step: int = 16) -> float:
    plane = size * size
    y_points = range(0, plane, y_step)
    y_count = (plane + y_step - 1) // y_step
    luma = sum(abs(a[k] - b[k]) for k in y_points) / y_count
    c_points = range(0, plane, chroma_step)
    c_count = (plane + chroma_step - 1) // chroma_step
    u = sum(abs(a[plane + k] - b[plane + k]) for k in c_points) / c_count
    v = sum(abs(a[plane * 2 + k] - b[plane * 2 + k]) for k in c_points) / c_count
    return luma + 0.18 * (u + v)


def _loop_edge_distance(a: bytes, b: bytes, size: int, step: int = 4) -> float:
    total = count = 0
    for y in range(2, size - 2, step):
        row = y * size
        for x in range(2, size - 2, step):
            k = row + x
            edge_a = abs(a[k + 1] - a[k - 1]) + abs(a[k + size] - a[k - size])
            edge_b = abs(b[k + 1] - b[k - 1]) + abs(b[k + size] - b[k - size])
            total += abs(edge_a - edge_b)
            count += 1
    return total / count if count else 0.0


def _loop_fine_motion_error(a: bytes, b: bytes, c: bytes, d: bytes, size: int, step: int = 16) -> float:
    plane = size * size
    points = range(0, plane, step)
    count = (plane + step - 1) // step
    return sum(abs((b[k] - a[k]) - (d[k] - c[k])) for k in points) / count


def _refine_loop_candidates_from_frames(
    frames: list[bytes], start: float, end: float, rate: float, size: int, candidates: list[dict]
) -> list[dict]:
    if len(frames) < 8 or not candidates or rate <= 0:
        return candidates

    window = max(3, round(rate * 0.16))  # About 160 ms of continuation, not one lucky pose.
    radius = max(2, round(rate / 12.0) + 1)  # Cover at least one coarse-search sample each way.
    count = len(frames)
    refined = []

    for candidate in candidates:
        coarse_i = round((candidate["start"] - start) * rate)
        coarse_j = round((candidate["end"] - start) * rate)
        exact_end = end - candidate["end"] <= max(1.0 / rate, 0.02)
        best = None

        i_lo = max(0, coarse_i - radius)
        i_hi = min(count - 2, coarse_i + radius)
        for i in range(i_lo, i_hi + 1):
            if exact_end:
                if end - (start + i / rate) < min(1.0, end - start):
                    continue
                # No post-end frames exist. Judge the wrap itself plus whether
                # outgoing motion continues naturally into the loop start.
                phase = _loop_yuv_distance(frames[-1], frames[i], size)
                edge = _loop_edge_distance(frames[-1], frames[i], size)
                motion = _loop_fine_motion_error(frames[-2], frames[-1], frames[i], frames[i + 1], size)
                score = phase + edge * 0.16 + motion * 0.18
                item = (score, i, count, phase)
                if best is None or item < best:
                    best = item
                continue

            j_lo = max(i + round(rate), coarse_j - radius)
            j_hi = min(count - window - 1, coarse_j + radius)
            for j in range(j_lo, j_hi + 1):
                phase = sum(_loop_yuv_distance(frames[i + k], frames[j + k], size) for k in range(window)) / window
                edge = sum(_loop_edge_distance(frames[i + k], frames[j + k], size) for k in range(window)) / window
                motion = _loop_fine_motion_error(frames[j - 1], frames[j], frames[i], frames[i + 1], size)
                seam_jump = _loop_yuv_distance(frames[j - 1], frames[i], size)
                natural_jump = _loop_yuv_distance(frames[j - 1], frames[j], size)
                score = phase + edge * 0.16 + motion * 0.18 + max(0.0, seam_jump - natural_jump) * 0.25
                item = (score, i, j, phase)
                if best is None or item < best:
                    best = item

        if best is None:
            refined.append({**candidate, "_fine_rank": float("inf")})
            continue
        score, i, j, phase = best
        refined.append({
            "start": start + i / rate,
            "end": end if exact_end else min(end, start + j / rate),
            "difference": phase,
            "_fine_rank": score,
        })

    refined.sort(key=lambda item: item.get("_fine_rank", float("inf")))
    return [{k: v for k, v in item.items() if k != "_fine_rank"} for item in refined]


def _refine_loop_candidates(path: Path, start: float, end: float, candidates: list[dict], source_fps: float) -> list[dict]:
    duration = end - start
    if duration <= 0 or not candidates:
        return candidates
    # ponytail: refine the whole selected range once instead of spawning FFmpeg
    # per candidate. Long ranges lower the refinement cadence to cap decode cost;
    # upgrade to candidate-local extracts only if >60 s loop searches become common.
    target_rate = min(30.0, max(12.0, 720.0 / duration))
    rate = min(target_rate, source_fps) if source_fps > 0 else target_rate
    size = 48
    command = [
        ffmpeg_exe(), "-v", "error", "-ss", f"{start:.6f}", "-i", str(path),
        "-t", f"{duration:.6f}", "-an",
        "-vf", f"fps={rate:.6f},scale={size}:{size}:flags=area,format=yuv444p",
        "-f", "rawvideo", "-pix_fmt", "yuv444p", "-",
    ]
    try:
        raw = _run(command, timeout=120).stdout
    except MediaError:
        return candidates  # Refinement is quality-only; coarse search is still valid.
    frame_bytes = size * size * 3
    frames = [raw[i * frame_bytes:(i + 1) * frame_bytes] for i in range(len(raw) // frame_bytes)]
    return _refine_loop_candidates_from_frames(frames, start, end, rate, size, candidates)

def find_best_loop(path: Path, start: float, end: float) -> dict:
    """Find up to three useful repeating-motion loops inside a video range.

    Match short frame sequences across each seam so position, direction and
    speed continue naturally. Very low-motion matches and loops spanning an
    obvious scene cut are poor user suggestions even when their seam score is
    mathematically tiny, so rank them out. Return only meaningfully distinct
    alternatives; the first candidate remains the API's best loop.
    """
    validate_media_options(start=start, end=end)
    info = probe_media(path)
    duration_total = max(0.0, info["duration"])
    if duration_total:
        start = max(0.0, min(start, duration_total))
        end = max(start, min(end, duration_total))
    duration = end - start
    if duration < 0.75:
        candidate = {"start": start, "end": end, "difference": 0.0}
        return {**candidate, "samples": 0, "match_found": False, "candidates": [candidate]}

    # ponytail: O(n^2) over tiny 32px grayscale frames. Even a ~100s clip is
    # only a few hundred samples; if multi-minute input becomes common, split
    # the search by scene before replacing this boring exhaustive scan.
    sample_rate = min(12.0, max(4.0, 180.0 / duration))
    size = 32
    command = [
        ffmpeg_exe(), "-v", "error", "-ss", f"{start:.6f}", "-i", str(path),
        "-t", f"{duration:.6f}", "-an",
        "-vf", f"fps={sample_rate:.6f},scale={size}:{size}:flags=area,format=gray",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ]
    raw = _run(command, timeout=120).stdout
    frame_bytes = size * size
    count = len(raw) // frame_bytes
    if count < 8:
        candidate = {"start": start, "end": end, "difference": 0.0}
        return {**candidate, "samples": count, "match_found": False, "candidates": [candidate]}
    frames = [raw[i * frame_bytes:(i + 1) * frame_bytes] for i in range(count)]

    def mae(a: bytes, b: bytes, step: int = 4) -> float:
        points = range(0, frame_bytes, step)
        return sum(abs(a[k] - b[k]) for k in points) / len(points)

    def motion_error(a: bytes, b: bytes, c: bytes, d: bytes) -> float:
        points = range(0, frame_bytes, 8)
        return sum(abs((b[k] - a[k]) - (d[k] - c[k])) for k in points) / len(points)

    frame_motion = [mae(frames[i], frames[i + 1], 8) for i in range(count - 1)]

    def motion_between(i: int, j: int) -> tuple[float, float]:
        values = frame_motion[i:min(j, len(frame_motion))]
        if not values:
            return 0.0, 0.0
        return sum(values) / len(values), max(values)

    window = 4
    min_frames = max(1, round(sample_rate))  # Never suggest sub-second loops.
    candidates = []

    # Candidate j is the exclusive end. If frames i..i+3 match j..j+3, the
    # source itself demonstrates that playback after j naturally continues from
    # i, including direction/speed rather than only one similar pose.
    for i in range(count - window):
        st = start + i / sample_rate
        for j in range(i + min_frames, count - window):
            et = start + j / sample_rate
            phase = sum(mae(frames[i + k], frames[j + k]) for k in range(window)) / window
            activity, peak_motion = motion_between(i, j)

            # A static/dialogue patch can have a perfect seam while making a
            # useless animation loop. A useful repeated phase should contain at
            # least roughly as much motion as its seam mismatch.
            if activity < max(0.15, phase * 0.9):
                continue

            # Reject a candidate that crosses an obvious cut. Normal fast body
            # motion scales with its local activity; a cut is a giant outlier.
            if et - st > 1.5 and peak_motion > max(20.0, activity * 8.0):
                continue

            seam_jump = mae(frames[j - 1], frames[i])
            natural_jump = mae(frames[j - 1], frames[j])
            seam_penalty = max(0.0, seam_jump - natural_jump) * 0.35
            trim = ((st - start) + (end - et)) / duration
            rank = phase + seam_penalty + trim * 6.0
            candidates.append({
                "start": st, "end": min(end, et), "difference": phase,
                "rank": rank, "duration": et - st,
            })

    # A source may itself be one complete authored cycle. There is no post-end
    # frame to compare, so keep exact-end candidates and judge whether the seam
    # jump behaves like the motion leaving the start.
    for i in range(count - window):
        st = start + i / sample_rate
        if end - st < max(1.0, duration * 0.25):
            continue
        activity, peak_motion = motion_between(i, count - 1)
        if activity < 0.15 or (end - st > 1.5 and peak_motion > max(20.0, activity * 8.0)):
            continue
        jump = mae(frames[-1], frames[i])
        seam_motion = motion_error(frames[-1], frames[i], frames[i], frames[i + 1])
        incoming_motion = motion_error(frames[-2], frames[-1], frames[i], frames[i + 1])
        trim = (st - start) / duration
        rank = jump + 0.22 * seam_motion + 0.12 * incoming_motion + trim * 6.0
        candidates.append({
            "start": st, "end": end, "difference": jump,
            "rank": rank, "duration": end - st,
        })

    if not candidates:
        candidate = {"start": start, "end": end, "difference": 0.0}
        return {**candidate, "samples": count, "match_found": False, "candidates": [candidate]}

    candidates.sort(key=lambda item: item["rank"])
    best_rank = candidates[0]["rank"]
    quality_limit = best_rank + max(3.0, best_rank * 0.45)
    selected = []

    for candidate in candidates:
        if candidate["rank"] > quality_limit:
            break
        duplicate = False
        for previous in selected:
            overlap = max(0.0, min(candidate["end"], previous["end"]) - max(candidate["start"], previous["start"]))
            shorter = min(candidate["duration"], previous["duration"])
            longer = max(candidate["duration"], previous["duration"])
            duration_ratio = shorter / longer
            center = (candidate["start"] + candidate["end"]) / 2
            previous_center = (previous["start"] + previous["end"]) / 2
            mostly_same_region = shorter and overlap / shorter > 0.75 and duration_ratio > 0.65
            same_cycle_shift = duration_ratio > 0.9 and abs(center - previous_center) < longer * 0.85
            if mostly_same_region or same_cycle_shift:
                duplicate = True
                break
        if duplicate:
            continue
        selected.append(candidate)
        if len(selected) == 3:
            break

    if not selected:
        selected = [candidates[0]]

    # The exhaustive pass deliberately uses tiny grayscale frames so searching
    # stays cheap. Refine only its finalists at source-like cadence with color
    # and edge information; this fixes 12 Hz boundary quantization and avoids
    # choosing a longer but visibly worse seam just because it preserves more
    # of the selected range.
    clean = [{"start": x["start"], "end": x["end"], "difference": x["difference"]} for x in selected]
    refined = _refine_loop_candidates(path, start, end, clean, float(info.get("fps") or 0.0))
    if refined:
        clean = refined
    best = clean[0]
    return {**best, "samples": count, "match_found": True, "candidates": clean}

def _fit_size(width: int, height: int, max_dimension: int) -> tuple[int, int]:
    if max(width, height) <= max_dimension:
        return width, height
    scale = max_dimension / max(width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _canvas_start_size(info: dict, mode: str, frame_height: int, fit: str = "cover") -> tuple[int, int]:
    validate_media_options(frame_height=frame_height)
    sw, sh = int(info["width"]), int(info["height"])
    if mode == "optimize":
        return _checked_canvas(*_fit_size(sw, sh, min(LARGE_DIMENSION_TRIGGER, max(sw, sh))))
    if mode in {"guide_long", "guide_square"}:
        display_w, display_h = GUIDE_LONG_DISPLAY if mode == "guide_long" else GUIDE_SQUARE_DISPLAY
        target_w, target_h = display_w * GUIDE_RENDER_SCALE, display_h * GUIDE_RENDER_SCALE
        # Start at 2x the profile display footprint when the source can support it.
        # This keeps crisp high-DPI output without wasting the 5 MB budget on 1000px
        # guide thumbnails that Steam only shows at ~160px wide. Never upscale.
        scale = min(1.0, sw / target_w, sh / target_h, LARGE_DIMENSION_TRIGGER / max(target_w, target_h))
        return _checked_canvas(max(1, round(target_w * scale)), max(1, round(target_h * scale)))

    # Framed Artwork/Workshop media must be at least Steam's native profile
    # width. Steam does not reliably upscale narrow uploaded tiles, so a
    # 561px-wide Workshop source would otherwise create ~109px tiles and leave
    # part of the 123px slots empty. This is the root cause of the "missing
    # right side" showcase regression seen in v8.
    base_w = 613 if mode == "artwork" else 630 if mode == "single" else 632
    if frame_height > 0:
        return _checked_canvas(base_w, max(1, frame_height))

    # Stretch is deliberately literal: keep the source pixel height and fill
    # the Steam width. This is useful for tall pre-made GIFs where the framing
    # is already right and the user only wants to remove a narrow profile gap.
    if fit == "stretch":
        return _checked_canvas(base_w, max(1, sh))

    return _checked_canvas(base_w, max(1, round(base_w * sh / sw)))


def _minimum_size(start_size: tuple[int, int], mode: str, frame_height: int) -> tuple[int, int]:
    w, h = start_size
    if mode == "optimize":
        # Optimize has no Guide/profile target. Keep source aspect ratio and let
        # the byte/palette search decide how far it actually needs to shrink.
        if min(w, h) <= OPTIMIZE_MIN_SIDE:
            return w, h
        scale = OPTIMIZE_MIN_SIDE / min(w, h)
        return max(1, round(w * scale)), max(1, round(h * scale))
    if mode in {"guide_long", "guide_square"}:
        display = GUIDE_LONG_DISPLAY if mode == "guide_long" else GUIDE_SQUARE_DISPLAY
        # If the source was too small for even the profile-sized canvas, don't upscale it.
        return start_size if w < display[0] or h < display[1] else display
    # Artwork/Workshop video starts at display-relevant resolution already.
    # If that cannot fit, trimming or FPS is a better trade than silently
    # making the profile showcase softer than Steam's own display width.
    return w, h

def _resolution_ladder(start: tuple[int, int], floor: tuple[int, int]) -> list[tuple[int, int]]:
    sizes = [start]
    cw, ch = start
    fw, fh = floor
    while cw > fw or ch > fh:
        # Gentle 8% steps. Snap to the floor instead of crossing it.
        nw = max(fw, round(cw * 0.92))
        nh = max(fh, round(ch * 0.92))
        if (nw, nh) == (cw, ch):
            break
        sizes.append((nw, nh))
        cw, ch = nw, nh
    return sizes


def _scale_filter(width: int, height: int, *, flags: str = "lanczos", matrix: str | None = None, extra: str = "") -> str:
    matrix_args = f":in_color_matrix={matrix}:out_color_matrix={matrix}" if matrix else ""
    return f"scale={width}:{height}{extra}:flags={flags}{matrix_args}"


def _source_filter(canvas_w: int, canvas_h: int, fps: float, fit: str, zoom: float, pan_x: float, pan_y: float, mode: str, matrix: str | None = None, tint: tuple[float, float, float, float] = (1, 0, 0, 0)) -> str:
    fps = max(1.0, float(fps))
    tint_filter = _tint_filter(tint)
    if mode == "optimize":
        return f"fps={fps:.6f},{SQUARE_PIXEL_FILTER},{_scale_filter(canvas_w, canvas_h, matrix=matrix)},setsar=1{tint_filter}"
    zoom = max(1.0, min(float(zoom), 4.0))
    px = min(1.0, max(0.0, (float(pan_x) + 1.0) / 2.0))
    py = min(1.0, max(0.0, (float(pan_y) + 1.0) / 2.0))
    matrix_args = f":in_color_matrix={matrix}:out_color_matrix={matrix}" if matrix else ""
    if fit == "contain":
        return (
            f"fps={fps:.6f},{SQUARE_PIXEL_FILTER},scale={canvas_w}:{canvas_h}:force_original_aspect_ratio=decrease:flags=lanczos{matrix_args},setsar=1{tint_filter},"
            f"pad={canvas_w}:{canvas_h}:(ow-iw)/2:(oh-ih)/2:black"
        )
    if fit == "stretch":
        base = f"fps={fps:.6f},{SQUARE_PIXEL_FILTER},scale={canvas_w}:{canvas_h}:flags=lanczos{matrix_args},setsar=1"
        if zoom <= 1.000001:
            return base + tint_filter
        return (
            f"{base},"
            f"scale='max(1,trunc(iw*{zoom:.6f}))':'max(1,trunc(ih*{zoom:.6f}))':flags=lanczos,"
            f"crop={canvas_w}:{canvas_h}:x='(iw-ow)*{px:.6f}':y='(ih-oh)*{py:.6f}',setsar=1{tint_filter}"
        )
    return (
        f"fps={fps:.6f},{SQUARE_PIXEL_FILTER},scale={canvas_w}:{canvas_h}:force_original_aspect_ratio=increase:flags=lanczos{matrix_args},setsar=1,"
        f"scale='max(1,trunc(iw*{zoom:.6f}))':'max(1,trunc(ih*{zoom:.6f}))':flags=lanczos,"
        f"crop={canvas_w}:{canvas_h}:x='(iw-ow)*{px:.6f}':y='(ih-oh)*{py:.6f}',setsar=1{tint_filter}"
    )



def _input_prefix(path: Path, start: float) -> list[str]:
    """Build the source-input portion of an FFmpeg command.

    Duration is intentionally *not* placed here. Crop encodes add a second
    palette input, and putting ``-t`` between the two inputs makes FFmpeg attach
    it to the wrong place. Keep the trim as an output option after every input.
    """
    command = [ffmpeg_exe(), "-y", "-v", "error"]
    if start > 0:
        command += ["-ss", f"{start:.6f}"]
    command += ["-i", str(path)]
    return command


def _duration_args(duration: float) -> list[str]:
    return ["-t", f"{duration:.6f}"] if duration > 0 else []


def _dither_for_colors(colors: int) -> str:
    # Low-color ordered dithering tends to add lots of bytes without recovering
    # enough color fidelity. Once the palette is moderately sized, gentle Bayer
    # dithering helps gradients while staying predictable for the size search.
    return "bayer:bayer_scale=5" if colors >= 32 else "none"


def _encode_single_onepass(
    path: Path,
    output: Path,
    source_filter: str,
    start: float,
    duration: float,
    colors: int,
) -> None:
    dither = _dither_for_colors(colors)
    filt = (
        f"[0:v]{source_filter},split[a][b];"
        f"[a]palettegen=max_colors={colors}:stats_mode=diff:reserve_transparent=0[p];"
        f"[b][p]paletteuse=dither={dither}:diff_mode=rectangle[out]"
    )
    command = _input_prefix(path, start) + [
        "-filter_complex", filt,
        "-map", "[out]", "-an",
    ] + _duration_args(duration) + [
        "-loop", "0", str(output),
    ]
    _run(command)


def _generate_palette(
    path: Path,
    palette_path: Path,
    source_filter: str,
    start: float,
    duration: float,
    colors: int,
) -> None:
    # The video/framing path is opaque, so don't waste one of GIF's scarce
    # palette entries on transparency.
    trim = f",trim=duration={duration:.6f},setpts=PTS-STARTPTS" if duration > 0 else ""
    vf = (
        f"{source_filter}{trim},"
        f"palettegen=max_colors={colors}:stats_mode=diff:reserve_transparent=0"
    )
    command = _input_prefix(path, start) + [
        "-an", "-vf", vf,
        "-frames:v", "1", str(palette_path),
    ]
    _run(command)


def _encode_box(
    path: Path,
    palette_path: Path,
    output: Path,
    source_filter: str,
    box: tuple[int, int, int, int],
    start: float,
    duration: float,
    dither: str,
) -> None:
    x0, y0, x1, y1 = box
    crop = f"crop={x1-x0}:{y1-y0}:{x0}:{y0}"
    filter_complex = (
        f"[0:v]{source_filter},{crop}[v];"
        f"[v][1:v]paletteuse=dither={dither}:diff_mode=rectangle[out]"
    )
    # IMPORTANT: -t must come *after* the palette input. v3 placed it before the
    # second -i, so Artwork/Workshop clips could ignore the requested End time
    # and encode the rest of the source. That forced tiny palettes and was the
    # reason the tall Artwork stress sample looked dramatically worse than it
    # should have.
    command = _input_prefix(path, start) + [
        "-i", str(palette_path),
        "-filter_complex", filter_complex,
        "-map", "[out]", "-an",
    ] + _duration_args(duration) + [
        "-loop", "0", str(output),
    ]
    _run(command)


def _encode_candidate(
    path: Path,
    work: Path,
    mode: str,
    canvas: tuple[int, int],
    fps: float,
    fit: str,
    zoom: float,
    pan_x: float,
    pan_y: float,
    start: float,
    duration: float,
    colors: int,
    box_indices: list[int] | None = None,
    matrix: str | None = None,
    tint: tuple[float, float, float, float] = (1, 0, 0, 0),
) -> tuple[list[bytes], list[int], dict, list[int]]:
    cw, ch = canvas
    geom = geometry_for(mode, cw, ch)
    boxes = geom["boxes"]
    indices = list(range(len(boxes))) if box_indices is None else list(box_indices)
    dither = _dither_for_colors(colors)
    source_filter = _source_filter(cw, ch, fps, fit, zoom, pan_x, pan_y, mode, matrix, tint)

    if len(boxes) == 1 and indices == [0]:
        out_path = work / f"candidate-{cw}x{ch}-{fps:.3f}-{colors}-1.gif"
        _encode_single_onepass(path, out_path, source_filter, start, duration, colors)
        data = out_path.read_bytes()
        out_path.unlink(missing_ok=True)
        return [data], [len(data)], geom, indices

    palette_path = work / f"palette-{cw}x{ch}-{fps:.3f}-{colors}.png"
    # Reuse the palette when the search probes one tile and later validates all
    # synchronized tiles at the same setting. TempDirectory owns cleanup.
    if not palette_path.exists():
        _generate_palette(path, palette_path, source_filter, start, duration, colors)

    out_paths = [
        work / f"candidate-{cw}x{ch}-{fps:.3f}-{colors}-{i+1}.gif"
        for i in indices
    ]
    workers = min(3, len(indices), max(1, (os.cpu_count() or 2) // 2))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(
                _encode_box,
                path,
                palette_path,
                out_path,
                source_filter,
                boxes[i],
                start,
                duration,
                dither,
            )
            for out_path, i in zip(out_paths, indices)
        ]
        for future in futures:
            future.result()

    outputs = [p.read_bytes() for p in out_paths]
    sizes = [len(data) for data in outputs]
    for p in out_paths:
        p.unlink(missing_ok=True)
    return outputs, sizes, geom, indices



def _encode_artwork_dither_candidate(
    path: Path,
    work: Path,
    canvas: tuple[int, int],
    fps: float,
    fit: str,
    zoom: float,
    pan_x: float,
    pan_y: float,
    start: float,
    duration: float,
    dither: str,
    matrix: str | None = None,
    tint: tuple[float, float, float, float] = (1, 0, 0, 0),
) -> tuple[list[bytes], list[int], dict]:
    """Encode both Artwork cuts once with one shared 256-color dithered stream."""
    cw, ch = canvas
    geom = geometry_for("artwork", cw, ch)
    source_filter = _source_filter(cw, ch, fps, fit, zoom, pan_x, pan_y, "artwork", matrix, tint)
    palette_path = work / f"quality-palette-{cw}x{ch}-{fps:.3f}.png"
    if not palette_path.exists():
        _generate_palette(path, palette_path, source_filter, start, duration, 256)

    boxes = geom["boxes"]
    out_paths = [work / f"quality-{dither}-{cw}x{ch}-{fps:.3f}-{i+1}.gif" for i in range(len(boxes))]
    split_labels = "".join(f"[q{i}]" for i in range(len(boxes)))
    filt = (
        f"[0:v]{source_filter}[v];"
        f"[v][1:v]paletteuse=dither={dither}:diff_mode=rectangle[q];"
        f"[q]split={len(boxes)}{split_labels};"
    )
    crops = []
    for i, (x0, y0, x1, y1) in enumerate(boxes):
        crops.append(f"[q{i}]crop={x1-x0}:{y1-y0}:{x0}:{y0}[out{i}]")
    command = _input_prefix(path, start) + [
        "-i", str(palette_path), "-filter_complex", filt + ";".join(crops),
    ]
    for i, out_path in enumerate(out_paths):
        command += ["-map", f"[out{i}]", "-an"] + _duration_args(duration) + [
            "-loop", "0", str(out_path),
        ]
    _run(command)
    outputs = [p.read_bytes() for p in out_paths]
    sizes = [len(data) for data in outputs]
    for p in out_paths:
        p.unlink(missing_ok=True)
    return outputs, sizes, geom


def _encode_adaptive_box(
    path: Path,
    output: Path,
    source_filter: str,
    box: tuple[int, int, int, int],
    start: float,
    duration: float,
    colors: int = 256,
) -> None:
    """Encode with a fresh palette for every frame.

    FFmpeg's ``stats_mode=single`` + ``paletteuse=new=1`` avoids forcing a
    whole clip through one global palette. This is especially important for
    short clips with strong reds/skin tones: if 256-color adaptive output fits,
    there is no reason to accept the flatter shared-palette look.
    """
    x0, y0, x1, y1 = box
    crop = f"crop={x1-x0}:{y1-y0}:{x0}:{y0}"
    filt = (
        f"[0:v]{source_filter},split[a][b];"
        f"[a]palettegen=max_colors={colors}:stats_mode=single:reserve_transparent=0[p];"
        f"[b][p]paletteuse=new=1:dither=none:diff_mode=rectangle,{crop}[out]"
    )
    command = _input_prefix(path, start) + [
        "-filter_complex", filt,
        "-map", "[out]", "-an",
    ] + _duration_args(duration) + [
        "-loop", "0", str(output),
    ]
    _run(command)


def _encode_adaptive_candidate(
    path: Path,
    work: Path,
    mode: str,
    canvas: tuple[int, int],
    fps: float,
    fit: str,
    zoom: float,
    pan_x: float,
    pan_y: float,
    start: float,
    duration: float,
    *,
    colors: int = 256,
    box_indices: list[int] | None = None,
    matrix: str | None = None,
    tint: tuple[float, float, float, float] = (1, 0, 0, 0),
) -> tuple[list[bytes], list[int], dict]:
    cw, ch = canvas
    geom = geometry_for(mode, cw, ch)
    boxes = geom["boxes"]
    indices = list(range(len(boxes))) if box_indices is None else list(box_indices)
    source_filter = _source_filter(cw, ch, fps, fit, zoom, pan_x, pan_y, mode, matrix, tint)
    out_paths = [work / f"adaptive-{cw}x{ch}-{fps:.3f}-{colors}-{i+1}.gif" for i in indices]

    if len(indices) == 1:
        _encode_adaptive_box(
            path, out_paths[0], source_filter, boxes[indices[0]], start, duration, colors
        )
    else:
        # Build the expensive per-frame palette once, then split that same
        # quantized stream into every Steam crop. This is byte-identical to the
        # old per-crop adaptive jobs in regression tests, but avoids decoding and
        # palette-generating the source up to five times.
        count = len(indices)
        split_labels = "".join(f"[q{i}]" for i in range(count))
        filt = (
            f"[0:v]{source_filter},split[a][b];"
            f"[a]palettegen=max_colors={colors}:stats_mode=single:reserve_transparent=0[p];"
            f"[b][p]paletteuse=new=1:dither=none:diff_mode=rectangle[q];"
            f"[q]split={count}{split_labels};"
        )
        crop_filters = []
        for out_i, box_i in enumerate(indices):
            x0, y0, x1, y1 = boxes[box_i]
            crop_filters.append(
                f"[q{out_i}]crop={x1-x0}:{y1-y0}:{x0}:{y0}[out{out_i}]"
            )
        command = _input_prefix(path, start) + [
            "-filter_complex", filt + ";".join(crop_filters),
        ]
        for out_i, out_path in enumerate(out_paths):
            command += ["-map", f"[out{out_i}]", "-an"] + _duration_args(duration) + [
                "-loop", "0", str(out_path),
            ]
        _run(command)

    outputs = [p.read_bytes() for p in out_paths]
    sizes = [len(x) for x in outputs]
    for p in out_paths:
        p.unlink(missing_ok=True)
    return outputs, sizes, geom



def _encode_workshop_local_adaptive_candidate(
    path: Path,
    work: Path,
    canvas: tuple[int, int],
    fps: float,
    fit: str,
    zoom: float,
    pan_x: float,
    pan_y: float,
    start: float,
    duration: float,
    matrix: str | None = None,
    tint: tuple[float, float, float, float] = (1, 0, 0, 0),
) -> tuple[list[bytes], list[int], dict]:
    """Give each Workshop slice its own fresh 256-color palette per frame."""
    cw, ch = canvas
    geom = geometry_for("workshop", cw, ch)
    boxes = geom["boxes"]
    source_filter = _source_filter(cw, ch, fps, fit, zoom, pan_x, pan_y, "workshop", matrix, tint)
    out_paths = [work / f"workshop-local-{cw}x{ch}-{fps:.3f}-{i+1}.gif" for i in range(len(boxes))]

    tile_labels = "".join(f"[tile{i}]" for i in range(len(boxes)))
    filters = [f"[0:v]{source_filter},split={len(boxes)}{tile_labels}"]
    for i, (x0, y0, x1, y1) in enumerate(boxes):
        filters.extend([
            f"[tile{i}]crop={x1-x0}:{y1-y0}:{x0}:{y0},split[a{i}][b{i}]",
            f"[a{i}]palettegen=max_colors=256:stats_mode=single:reserve_transparent=0[p{i}]",
            f"[b{i}][p{i}]paletteuse=new=1:dither=none:diff_mode=rectangle[out{i}]",
        ])

    command = _input_prefix(path, start) + ["-filter_complex", ";".join(filters)]
    for i, out_path in enumerate(out_paths):
        command += ["-map", f"[out{i}]", "-an"] + _duration_args(duration) + [
            "-loop", "0", str(out_path),
        ]
    _run(command)

    outputs = [p.read_bytes() for p in out_paths]
    sizes = [len(data) for data in outputs]
    for p in out_paths:
        p.unlink(missing_ok=True)
    return outputs, sizes, geom

def _adaptive_sizes_to_try(start_size: tuple[int, int], floor_size: tuple[int, int], mode: str) -> list[tuple[int, int]]:
    if mode not in SINGLE_RESIZABLE_MODES or start_size == floor_size:
        return [start_size]
    # A short Guide can often keep full 256-color adaptive palettes if we trade
    # a little resolution. Use gentle 7% steps and never cross the 275px floor.
    sizes = [start_size]
    cw, ch = start_size
    fw, fh = floor_size
    while (cw, ch) != (fw, fh):
        nw = max(fw, round(cw * 0.93))
        nh = max(fh, round(ch * 0.93))
        if (nw, nh) == (cw, ch):
            nw, nh = fw, fh
        sizes.append((nw, nh))
        cw, ch = nw, nh
        if len(sizes) >= 14:
            if sizes[-1] != floor_size:
                sizes.append(floor_size)
            break
    return sizes

def _fit_artwork_gifs(outputs: list[bytes], limit: int) -> tuple[list[bytes], list[int]] | None:
    """Try bounded compression without changing either cut's geometry or clock."""
    executable = Path(__file__).resolve().parent / "bin" / "gifsicle.exe"
    if not executable.is_file() or max(map(len, outputs)) > min(limit * 2, 10_000_000):
        return None
    from PIL import Image

    def timing(data: bytes) -> tuple:
        with Image.open(io.BytesIO(data)) as im:
            size, loop = im.size, im.info.get("loop")
            delays = []
            for index in range(im.n_frames):
                im.seek(index)
                delays.append(im.info.get("duration", 0))
        return size, loop, delays

    fitted, losses = [], []
    try:
        for original in outputs:
            if len(original) < limit:
                fitted.append(original)
                losses.append(0)
                continue
            clock = timing(original)
            # ponytail: at most three 15-second passes per oversized cut; harder
            # clips use the existing palette/FPS fallback, never more distortion.
            for loss in (0, 5, 10):
                result = subprocess.run(
                    [str(executable), "-O3", f"--lossy={loss}"], input=original,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                    timeout=15,
                )
                data = result.stdout
                if 0 < len(data) < limit and data.startswith((b"GIF87a", b"GIF89a")):
                    if timing(data) != clock:
                        return None
                    fitted.append(data)
                    losses.append(loss)
                    break
            else:
                return None
    except (OSError, ValueError, EOFError, IndexError, subprocess.SubprocessError):
        return None
    return fitted, losses


def _search_at_fps(
    path: Path,
    work: Path,
    mode: str,
    limit: int,
    *,
    start_size: tuple[int, int],
    floor_size: tuple[int, int],
    fps: float,
    fit: str,
    zoom: float,
    pan_x: float,
    pan_y: float,
    start: float,
    duration: float,
    min_colors: int = 16,
    matrix: str | None = None,
    tint: tuple[float, float, float, float] = (1, 0, 0, 0),
) -> dict | None:
    """Find the highest useful shared palette at one FPS/resolution.

    GIF size is not perfectly linear in palette size, but it is monotonic enough
    locally for a bounded binary search. Final all-tile validation remains the
    source of truth.
    """
    min_colors = max(2, min(255, int(min_colors)))
    sizes_to_try = [start_size]
    passes = 0
    size_index = 0

    while size_index < len(sizes_to_try):
        canvas = sizes_to_try[size_index]

        passes += 1
        outputs256, sizes256, geom, _ = _encode_candidate(
            path, work, mode, canvas, fps, fit, zoom, pan_x, pan_y,
            start, duration, 256, matrix=matrix, tint=tint,
        )
        if max(sizes256) <= limit:
            return {
                "canvas": canvas, "colors": 256, "outputs": outputs256,
                "sizes": sizes256, "geom": geom, "resize_steps": size_index,
                "passes": passes, "palette_mode": "shared",
            }

        target = max(range(len(sizes256)), key=sizes256.__getitem__)
        fail_color, fail_size = 256, sizes256[target]

        # Establish a known fitting lower bound. Protect-colors raises this floor;
        # if even that floor cannot fit, Guide should resize and crop modes should
        # let the outer FPS fallback decide rather than wasting palette probes.
        # Crop modes usually fit comfortably at 128 colors, which is a far
        # more useful lower bracket than probing 16/36 colors first. Guide is
        # much tighter, so keep its explicit quality floor as the first probe.
        seed_color = min_colors if mode in SINGLE_RESIZABLE_MODES else max(min_colors, 128)
        passes += 1
        low_outputs, low_sizes, _, _ = _encode_candidate(
            path, work, mode, canvas, fps, fit, zoom, pan_x, pan_y,
            start, duration, seed_color, [target], matrix=matrix, tint=tint,
        )
        if low_sizes[0] > limit and seed_color != min_colors:
            passes += 1
            low_outputs, low_sizes, _, _ = _encode_candidate(
                path, work, mode, canvas, fps, fit, zoom, pan_x, pan_y,
                start, duration, min_colors, [target], matrix=matrix, tint=tint,
            )
            seed_color = min_colors
        if low_sizes[0] > limit:
            if mode in SINGLE_RESIZABLE_MODES and canvas != floor_size:
                ratio = math.sqrt(limit / max(1, low_sizes[0])) * 0.97
                ratio = min(0.92, max(0.75, ratio))
                nw = max(floor_size[0], round(canvas[0] * ratio))
                nh = max(floor_size[1], round(canvas[1] * ratio))
                next_size = (nw, nh)
                if next_size == canvas:
                    next_size = floor_size
                sizes_to_try.append(next_size)
                size_index += 1
                continue
            return None

        fit_color, fit_size = seed_color, low_sizes[0]
        fit_outputs, fit_sizes = low_outputs, low_sizes
        tried = {fit_color, fail_color}

        # Palette size has byte-depth cliffs, so byte interpolation can repeatedly
        # miss fitting colors. Seven midpoint probes bound the remaining gap to 2.
        for _probe in range(7):
            if fail_color - fit_color <= 1:
                break
            guess = (fit_color + fail_color) // 2
            tried.add(guess)

            passes += 1
            one_outputs, one_sizes, _, _ = _encode_candidate(
                path, work, mode, canvas, fps, fit, zoom, pan_x, pan_y,
                start, duration, guess, [target], matrix=matrix, tint=tint,
            )
            size = one_sizes[0]
            if size <= limit:
                fit_color, fit_size = guess, size
                fit_outputs, fit_sizes = one_outputs, one_sizes
            else:
                fail_color, fail_size = guess, size

        chosen = fit_color
        if len(sizes256) == 1:
            return {
                "canvas": canvas, "colors": chosen, "outputs": fit_outputs,
                "sizes": fit_sizes, "geom": geom, "resize_steps": size_index,
                "passes": passes, "palette_mode": "shared",
            }

        # Validate every synchronized crop with the same palette. The original
        # worst tile almost always remains the limiter; if another tile takes over,
        # tighten once against that tile instead of restarting the whole search.
        passes += 1
        all_outputs, all_sizes, all_geom, _ = _encode_candidate(
            path, work, mode, canvas, fps, fit, zoom, pan_x, pan_y,
            start, duration, chosen, matrix=matrix, tint=tint,
        )
        if max(all_sizes) <= limit:
            return {
                "canvas": canvas, "colors": chosen, "outputs": all_outputs,
                "sizes": all_sizes, "geom": all_geom,
                "resize_steps": size_index, "passes": passes, "palette_mode": "shared",
            }

        target = max(range(len(all_sizes)), key=all_sizes.__getitem__)
        fail_color, fail_size = chosen, all_sizes[target]
        passes += 1
        low_outputs, low_sizes, _, _ = _encode_candidate(
            path, work, mode, canvas, fps, fit, zoom, pan_x, pan_y,
            start, duration, min_colors, [target], matrix=matrix, tint=tint,
        )
        if low_sizes[0] <= limit:
            fit_color, fit_size = min_colors, low_sizes[0]
            tried = {fit_color, fail_color}
            for _probe in range(4):
                if fail_color - fit_color <= 1:
                    break
                guess = (fit_color + fail_color) // 2
                tried.add(guess)
                passes += 1
                _, one_sizes, _, _ = _encode_candidate(
                    path, work, mode, canvas, fps, fit, zoom, pan_x, pan_y,
                    start, duration, guess, [target], matrix=matrix, tint=tint,
                )
                size = one_sizes[0]
                if size <= limit:
                    fit_color, fit_size = guess, size
                else:
                    fail_color, fail_size = guess, size

            passes += 1
            all_outputs, all_sizes, all_geom, _ = _encode_candidate(
                path, work, mode, canvas, fps, fit, zoom, pan_x, pan_y,
                start, duration, fit_color, matrix=matrix, tint=tint,
            )
            if max(all_sizes) <= limit:
                return {
                    "canvas": canvas, "colors": fit_color, "outputs": all_outputs,
                    "sizes": all_sizes, "geom": all_geom,
                    "resize_steps": size_index, "passes": passes, "palette_mode": "shared",
                }

        if mode in SINGLE_RESIZABLE_MODES and canvas != floor_size:
            nw = max(floor_size[0], round(canvas[0] * 0.92))
            nh = max(floor_size[1], round(canvas[1] * 0.92))
            next_size = (nw, nh)
            if next_size != canvas:
                sizes_to_try.append(next_size)
                size_index += 1
                continue
        return None

    return None

def _fps_ladder(requested_fps: float, adaptive_fps: bool) -> list[float]:
    requested_fps = max(1.0, float(requested_fps))
    if not adaptive_fps:
        return [requested_fps]

    floor = 8.0
    # Only a few coarse alternatives. The goal is not to search every FPS; it is
    # to avoid the much uglier failure mode where a 20-ish-color palette washes
    # out the image merely to preserve motion that GIF cannot afford.
    raw = [requested_fps, requested_fps * (2.0 / 3.0), requested_fps * 0.5]
    if requested_fps >= 18:
        raw.append(requested_fps * 0.4)
    if requested_fps >= 36:
        raw.append(requested_fps / 3.0)
        raw.append(requested_fps * 0.25)
    raw.append(floor)

    values: list[float] = []
    for value in sorted(raw, reverse=True):
        value = max(floor, min(requested_fps, value))
        # Integer rates are friendlier to GIF's centisecond timing. Preserve
        # fractional source rates at the requested setting, but round fallbacks.
        if abs(value - requested_fps) > 1e-6:
            value = float(max(floor, round(value)))
        if not any(abs(value - existing) < 0.01 for existing in values):
            values.append(value)
    return values


def _fallback_score(candidate: dict, fps_value: float, requested_fps: float, start_size: tuple[int, int]) -> float:
    """Balanced last-resort ranking when no candidate reaches the color floor."""
    colors = max(2, int(candidate["colors"]))
    cw, ch = candidate["canvas"]
    sw, sh = start_size
    color_term = min(1.0, colors / PROTECT_COLOR_TARGET)
    motion_term = min(1.0, fps_value / max(1.0, min(requested_fps, 24.0)))
    area_term = min(1.0, math.sqrt((cw * ch) / max(1, sw * sh)))
    return 0.48 * color_term + 0.37 * motion_term + 0.15 * area_term


def _protect_local_probe_allowed(canvas: tuple[int, int], frame_count: int) -> bool:
    # ponytail: a fixed pixel-frame ceiling bounds expensive local-palette probes;
    # replace it with a sampled entropy estimate only if low-detail tall clips
    # prove they are being denied a materially better result.
    return canvas[0] * canvas[1] * frame_count <= PROTECT_LOCAL_PIXEL_FRAME_BUDGET


def _smooth_loop_video(path: Path, output: Path, canvas: tuple[int, int], fps: float,
                       fit: str, zoom: float, pan_x: float, pan_y: float, mode: str,
                       matrix: str | None, start: float, frame_count: int, blend_frames: int,
                       tint: tuple[float, float, float, float] = (1, 0, 0, 0)) -> None:
    source = _source_filter(*canvas, fps, fit, zoom, pan_x, pan_y, mode, matrix, tint)
    blend = blend_frames / fps
    offset = (frame_count - 2 * blend_frames) / fps
    graph = (
        f"[0:v]{source},trim=end_frame={frame_count},format=gbrp,settb=AVTB,split=2[a][b];"
        f"[a]trim=start_frame={blend_frames},setpts=PTS-STARTPTS,fps={fps:.6f},settb=AVTB[main];"
        f"[b]trim=end_frame={blend_frames},setpts=PTS-STARTPTS,fps={fps:.6f},settb=AVTB[head];"
        f"[main][head]xfade=transition=fade:duration={blend:.9f}:offset={offset:.9f}[loop]"
    )
    # Lossless RGB intermediate avoids re-decoding the blend for every palette/FPS probe.
    _run(_input_prefix(path, start) + ["-filter_complex", graph, "-map", "[loop]", "-an",
         "-frames:v", str(frame_count - blend_frames), "-c:v", "ffv1", "-pix_fmt", "bgr0", str(output)])


def process_media(
    path: Path,
    mode: str,
    limit: int = STEAM_LIMIT,
    *,
    frame_height: int = 0,
    fit: str = "cover",
    zoom: float = 1.0,
    pan_x: float = 0.0,
    pan_y: float = 0.0,
    start: float = 0.0,
    end: float = 0.0,
    fps: float = 0.0,
    adaptive_fps: bool = False,
    loop_blend: float = 0.0,
    tint: tuple[float, float, float, float] = (1, 0, 0, 0),
) -> tuple[bytes, dict]:
    validate_media_options(frame_height=frame_height, zoom=zoom, pan_x=pan_x, pan_y=pan_y,
                           start=start, end=end, fps=fps, loop_blend=loop_blend, limit=limit)
    if mode not in {"artwork", "workshop", "single", "optimize", "guide_long", "guide_square"}:
        raise MediaError("Invalid mode")
    if fit not in {"cover", "contain", "stretch"}:
        fit = "cover"

    _tint_filter(tint)
    info = probe_media(path)
    source_duration = float(info["duration"] or 0.0)
    start = max(0.0, float(start or 0.0))
    end = float(end or 0.0)
    if source_duration > 0:
        start = min(start, max(0.0, source_duration - 0.1))
    if end <= start:
        end = source_duration if source_duration > start else start + 4.0
    if source_duration > 0:
        end = min(float(end), source_duration)
    duration = max(0.1, end - start)

    source_fps = float(info["fps"] or 24.0)
    user_requested_fps = max(1.0, min(float(fps or source_fps), 120.0))
    requested_fps = min(user_requested_fps, GIF_MAX_FPS)
    fps_capped_for_gif = requested_fps + 0.01 < user_requested_fps
    if not math.isfinite(loop_blend) or not 0 <= loop_blend <= 1:
        raise MediaError("Loop transition must be between 0 and 1 second.")
    if loop_blend:
        if path.suffix.lower() == ".gif":
            raise MediaError("Smooth loop transition currently requires a video source.")
        canvas = _canvas_start_size(info, mode, int(frame_height or 0), fit)
        frame_count = math.floor(duration * requested_fps + 1e-6)
        if canvas[0] * canvas[1] * frame_count > 160_000_000:
            raise MediaError("Smooth loop preparation is too large; shorten the clip or lower its height/FPS.")
        blend_frames = max(1, math.floor(loop_blend * requested_fps + 0.5))
        if frame_count <= blend_frames * 2:
            raise MediaError("Loop transition must be shorter than half the selected clip.")
        blend = blend_frames / requested_fps
        output_duration = (frame_count - blend_frames) / requested_fps
        with tempfile.TemporaryDirectory(prefix="steam-loop-") as td:
            prepared = Path(td) / "loop.mkv"
            _smooth_loop_video(path, prepared, canvas, requested_fps, fit, zoom, pan_x, pan_y,
                               mode, info.get("color_matrix"), start, frame_count, blend_frames, tint)
            data, meta = process_media(prepared, mode, limit, frame_height=canvas[1], fit="stretch",
                                       end=output_duration, fps=requested_fps, adaptive_fps=adaptive_fps)
        meta.update(source_dimensions=[info["width"], info["height"]], source_fps=source_fps,
                    source_duration=source_duration, start=start, end=end, selected_duration=duration,
                    user_requested_fps=user_requested_fps, fps_capped_for_gif=fps_capped_for_gif,
                    loop_blend=blend, duration=output_duration, frame_height_setting=int(frame_height or 0),
                    fit=fit, zoom=zoom, pan_x=pan_x, pan_y=pan_y,
                    color_matrix=info.get("color_matrix"), color_matrix_reason=info.get("color_matrix_reason"))
        meta["quality_mode"] += f" · {blend:g}s loop crossfade"
        return data, meta

    start_size = _canvas_start_size(info, mode, int(frame_height or 0), fit)

    # Long Guide videos can make a 1000px first probe absurdly expensive even
    # though the 5 MB GIF budget can never sustain that many pixel-frames. Cap
    # only the *starting probe* by a generous pixel-frame budget; short clips
    # still get the full 1000px opportunity, and we never start below 275px tall.
    if mode == "optimize":
        estimated_frames_for_start = max(1, math.ceil(duration * requested_fps))
        pixel_frames = start_size[0] * start_size[1] * estimated_frames_for_start
        optimize_floor = _minimum_size(start_size, mode, int(frame_height or 0))
        if pixel_frames > GUIDE_VIDEO_PIXEL_FRAME_BUDGET and start_size != optimize_floor:
            scale = math.sqrt(GUIDE_VIDEO_PIXEL_FRAME_BUDGET / pixel_frames)
            target_h = max(optimize_floor[1], math.floor(start_size[1] * scale))
            target_w = max(optimize_floor[0], round(start_size[0] * target_h / start_size[1]))
            start_size = (target_w, target_h)

    floor_size = _minimum_size(start_size, mode, int(frame_height or 0))

    # Protect colors uses a higher Artwork floor because real flesh-heavy clips
    # still showed obvious contour bands at 128-166 shared colors. A 36-color
    # search floor remains available so a usable fallback can still be ranked.
    balanced_color_floor = (
        PROTECT_SHARED_FLOOR if adaptive_fps and mode == "artwork"
        else 64 if mode in GUIDE_CROP_MODES or (adaptive_fps and mode in SINGLE_RESIZABLE_MODES)
        else 36
    )
    # Artwork cannot shrink below Steam's display footprint. Keep a
    # lower search floor so the final ranking can still return a usable result
    # when no FPS reaches the protected floor. Workshop
    # already has five separate 5 MB slices, so retain its motion-first policy.
    search_color_floor = 36 if adaptive_fps and mode == "artwork" else balanced_color_floor
    fps_values = _fps_ladder(requested_fps, adaptive_fps)
    if adaptive_fps and mode in GUIDE_CROP_MODES and requested_fps > 20:
        # A ~60% step often preserves full local palettes on long Guide GIFs
        # while still looking smooth; it avoids spending many passes shaving
        # colors off a barely-too-large higher-FPS candidate.
        guide_rate = float(max(8, round(requested_fps * 0.6)))
        if not any(abs(guide_rate - value) < 0.01 for value in fps_values):
            fps_values.append(guide_rate)
            fps_values.sort(reverse=True)
    matrix = info.get("color_matrix")

    chosen_result: dict | None = None
    chosen_fps = requested_fps
    candidate_results: list[tuple[dict, float]] = []
    artwork_side_adaptive: dict[float, tuple[bytes, int]] = {}
    artwork_requested_full: dict | None = None
    total_passes = 0

    with tempfile.TemporaryDirectory(prefix="steam-media-") as td:
        work = Path(td)
        # Guide tiles are only ~160px wide on-profile, so spending the byte budget
        # on local color fidelity is usually a better trade than keeping 2x pixels
        # with a visibly flattened shared palette. Artwork/Workshop keep the older
        # threshold because motion and larger display area matter more there.
        healthy_shared_floor = (
            PROTECT_SHARED_FLOOR if mode in GUIDE_CROP_MODES or (adaptive_fps and mode == "artwork")
            else 64
        )

        def try_adaptive_at(fps_value: float) -> dict | None:
            """Try per-frame palettes first, including a small near-fit color search.

            The old path jumped straight from adaptive 256 to one shared palette.
            That is exactly where short colorful clips could look flatter even
            though a ~200-color per-frame encode would still fit. Only search
            local palette sizes when 256 colors is already within 25% of the
            byte limit; otherwise a shared palette is the cheaper/better route.
            """
            nonlocal total_passes, artwork_requested_full
            estimated_frames = max(1, math.ceil(duration * fps_value))
            adaptive_frame_limit = GUIDE_ADAPTIVE_FRAME_LIMIT if mode in GUIDE_CROP_MODES else ADAPTIVE_FRAME_LIMIT
            if estimated_frames > adaptive_frame_limit:
                return None
            if (
                adaptive_fps and mode == "artwork"
                and not _protect_local_probe_allowed(start_size, estimated_frames)
            ):
                return None
            adaptive_ladder = _adaptive_sizes_to_try(start_size, floor_size, mode)
            # Guide canvases are small and have a meaningful Steam display floor.
            # Probe that floor first: if full local palettes cannot fit there, no
            # larger resolution can. If it does fit, walk upward until the first
            # failure instead of burning passes from 2x resolution downward.
            guide_floor_first = (
                mode in GUIDE_CROP_MODES
                and math.ceil(duration * requested_fps) > ADAPTIVE_FRAME_LIMIT
            )
            if guide_floor_first:
                adaptive_ladder = list(reversed(adaptive_ladder))
            best_guide: dict | None = None
            for adaptive_index, adaptive_size in enumerate(adaptive_ladder):
                # Workshop has five independent GIF budgets. When Protect colors
                # is enabled, spend that otherwise-unused color capacity locally:
                # each slice gets its own 256-color palette per frame. If any
                # slice is too large, fall straight back to the proven shared-
                # canvas adaptive path below.
                if (
                    adaptive_fps and mode == "workshop"
                    and adaptive_size[0] * adaptive_size[1] * estimated_frames <= WORKSHOP_LOCAL_PIXEL_FRAME_BUDGET
                ):
                    # ponytail: bound five independent per-frame palette generators
                    # to ~50M pixel-frames; longer/taller clips use the proven
                    # shared-canvas adaptive path below instead of risking a
                    # pathological FFmpeg palettegen run.
                    total_passes += 1
                    local_outputs, local_sizes, local_geom = _encode_workshop_local_adaptive_candidate(
                        path, work, adaptive_size, fps_value, fit, zoom, pan_x, pan_y,
                        start, duration, matrix=matrix, tint=tint,
                    )
                    if max(local_sizes) <= limit:
                        return {
                            "canvas": adaptive_size, "colors": 256, "outputs": local_outputs,
                            "sizes": local_sizes, "geom": local_geom,
                            "resize_steps": adaptive_index, "passes": total_passes,
                            "palette_mode": "adaptive", "palette_scope": "per-slice",
                        }

                total_passes += 1
                outputs256, sizes256, adaptive_geom = _encode_adaptive_candidate(
                    path, work, mode, adaptive_size, fps_value, fit, zoom, pan_x, pan_y,
                    start, duration, colors=256, matrix=matrix, tint=tint,
                )
                if mode == "artwork" and len(outputs256) > 1 and sizes256[1] <= limit:
                    artwork_side_adaptive[fps_value] = (outputs256[1], sizes256[1])
                worst_size = max(sizes256)
                if worst_size <= limit:
                    result = {
                        "canvas": adaptive_size, "colors": 256, "outputs": outputs256,
                        "sizes": sizes256, "geom": adaptive_geom,
                        "resize_steps": max(0, len(adaptive_ladder) - 1 - adaptive_index) if guide_floor_first else adaptive_index,
                        "passes": total_passes, "palette_mode": "adaptive",
                    }
                    if not guide_floor_first:
                        return result
                    best_guide = result
                    continue

                if guide_floor_first and best_guide is not None:
                    return best_guide

                # Keep one near-fit probe for motion rescue, after the existing
                # source-rate palette search has had its chance to fit cleanly.
                if (mode == "artwork" and adaptive_fps and fps_value == requested_fps
                        and worst_size <= min(limit * 2, 10_000_000)):
                    artwork_requested_full = {
                        "canvas": adaptive_size, "colors": 256, "outputs": outputs256,
                        "sizes": sizes256, "geom": adaptive_geom,
                        "resize_steps": adaptive_index, "palette_mode": "adaptive",
                    }

                # If the full local-palette encode only just misses, preserve the
                # per-frame color behavior and find the highest local palette that
                # fits before falling back to a shared palette.
                if worst_size <= limit * ADAPTIVE_NEAR_FIT_RATIO and not guide_floor_first:
                    target = max(range(len(sizes256)), key=sizes256.__getitem__)
                    total_passes += 1
                    low_outputs, low_sizes, _ = _encode_adaptive_candidate(
                        path, work, mode, adaptive_size, fps_value, fit, zoom, pan_x, pan_y,
                        start, duration, colors=ADAPTIVE_COLOR_FLOOR,
                        box_indices=[target], matrix=matrix, tint=tint,
                    )
                    if low_sizes[0] <= limit:
                        low_color = ADAPTIVE_COLOR_FLOOR
                        low_size = low_sizes[0]
                        high_size = sizes256[target]

                        # Some FFmpeg palettegen max_colors values are
                        # pathologically slow on real GIF inputs even when the
                        # adjacent values finish in seconds. Stay on a small
                        # 16-color ladder instead of probing arbitrary integers.
                        # ponytail: this can leave at most 15 palette entries on
                        # the table; refine only if a real sample shows visible
                        # loss, because bounded runtime matters more here.
                        estimate = low_color
                        if high_size > low_size:
                            frac = (limit - low_size) / (high_size - low_size)
                            estimate = math.floor(low_color + max(0.0, min(1.0, frac)) * (256 - low_color))
                        levels = list(range(240, low_color - 1, -16))
                        if low_color not in levels:
                            levels.append(low_color)
                        levels = sorted(set(levels))
                        probe_color = max((c for c in levels if c <= estimate), default=low_color)
                        chosen = low_color

                        def probe_local(color):
                            nonlocal total_passes
                            total_passes += 1
                            _, one_sizes, _ = _encode_adaptive_candidate(
                                path, work, mode, adaptive_size, fps_value, fit, zoom, pan_x, pan_y,
                                start, duration, colors=color, box_indices=[target], matrix=matrix, tint=tint,
                            )
                            return one_sizes[0]

                        probe_size = low_size if probe_color == low_color else probe_local(probe_color)
                        if probe_size <= limit:
                            chosen = probe_color
                            higher = next((c for c in levels if c > probe_color), None)
                            if higher is not None and higher < 256 and probe_local(higher) <= limit:
                                chosen = higher
                        else:
                            lower = next((c for c in reversed(levels) if c < probe_color), low_color)
                            if lower == low_color or probe_local(lower) <= limit:
                                chosen = lower

                        total_passes += 1
                        all_outputs, all_sizes, all_geom = _encode_adaptive_candidate(
                            path, work, mode, adaptive_size, fps_value, fit, zoom, pan_x, pan_y,
                            start, duration, colors=chosen, matrix=matrix, tint=tint,
                        )
                        if max(all_sizes) <= limit:
                            return {
                                "canvas": adaptive_size, "colors": chosen,
                                "outputs": all_outputs, "sizes": all_sizes,
                                "geom": all_geom, "resize_steps": adaptive_index,
                                "passes": total_passes, "palette_mode": "adaptive",
                            }

                # In floor-first Guide search, a failed minimum-size 256-color
                # probe means every larger size will also fail at this FPS. If a
                # near-fit local-palette search above did not return a result, stop.
                if guide_floor_first and adaptive_index == 0:
                    return None

                # Guide may trade a little resolution and retry full local palettes.
                # Artwork/Workshop have no smaller display-relevant floor here.
            return best_guide


        # Guide/Long Guide are displayed at only 160px wide. Preserve the
        # source/requested FPS before spending bytes on hidden resolution or
        # per-frame palettes: a healthy shared palette at native-ish size keeps
        # motion and also avoids the temporal palette shimmer seen on d896.
        if adaptive_fps and mode in GUIDE_CROP_MODES:
            # Start at Steam's real display footprint and spend the byte budget
            # in this order: requested FPS, palette depth, then extra resolution.
            # Once a healthy shared palette fits, estimate one larger canvas at
            # that same palette. ponytail: one correction pass can leave a little
            # resolution on the table; only add a full search if a real Guide
            # sample shows a visible loss that this bounded probe cannot recover.
            requested_shared = _search_at_fps(
                path, work, mode, limit,
                start_size=floor_size, floor_size=floor_size, fps=requested_fps,
                fit=fit, zoom=zoom, pan_x=pan_x, pan_y=pan_y, start=start, duration=duration,
                min_colors=healthy_shared_floor, matrix=matrix, tint=tint,
            )
            if requested_shared is not None:
                total_passes += int(requested_shared.get("passes", 0))
                best_shared = requested_shared
                worst_size = max(requested_shared["sizes"])
                max_scale = min(
                    start_size[0] / max(1, floor_size[0]),
                    start_size[1] / max(1, floor_size[1]),
                )
                scale = min(max_scale, math.sqrt(limit / max(1, worst_size)) * 0.96)
                if scale > 1.04:
                    target = (
                        max(floor_size[0], round(floor_size[0] * scale)),
                        max(floor_size[1], round(floor_size[1] * scale)),
                    )
                    total_passes += 1
                    up_outputs, up_sizes, up_geom, _ = _encode_candidate(
                        path, work, mode, target, requested_fps, fit, zoom, pan_x, pan_y,
                        start, duration, int(requested_shared["colors"]), matrix=matrix, tint=tint,
                    )
                    if max(up_sizes) <= limit:
                        best_shared = {
                            "canvas": target, "colors": int(requested_shared["colors"]),
                            "outputs": up_outputs, "sizes": up_sizes, "geom": up_geom,
                            "resize_steps": 0, "passes": total_passes, "palette_mode": "shared",
                        }
                    else:
                        corrected_scale = scale * math.sqrt(limit / max(up_sizes)) * 0.97
                        corrected = (
                            max(floor_size[0], round(floor_size[0] * corrected_scale)),
                            max(floor_size[1], round(floor_size[1] * corrected_scale)),
                        )
                        if corrected not in {floor_size, target}:
                            total_passes += 1
                            fix_outputs, fix_sizes, fix_geom, _ = _encode_candidate(
                                path, work, mode, corrected, requested_fps, fit, zoom, pan_x, pan_y,
                                start, duration, int(requested_shared["colors"]), matrix=matrix, tint=tint,
                            )
                            if max(fix_sizes) <= limit:
                                best_shared = {
                                    "canvas": corrected, "colors": int(requested_shared["colors"]),
                                    "outputs": fix_outputs, "sizes": fix_sizes, "geom": fix_geom,
                                    "resize_steps": 0, "passes": total_passes, "palette_mode": "shared",
                                }
                candidate_results.append((best_shared, requested_fps))
                chosen_result = best_shared
                chosen_fps = requested_fps

        requested_frame_count = math.ceil(duration * requested_fps)
        short_local_clip = (
            requested_frame_count <= ADAPTIVE_FRAME_LIMIT
            and (
                mode != "artwork"
                or not adaptive_fps
                or _protect_local_probe_allowed(start_size, requested_frame_count)
            )
        )

        # Protect-colors quality rescue for Artwork. A shared 256-color palette
        # keeps the dither pattern stable across frames; Burkes was the best
        # quality/size compromise across the reference set, with Sierra2 as the
        # cheaper second attempt. If neither fits after the same bounded
        # Gifsicle rescue used by v11.26, the proven adaptive/no-dither path
        # below remains unchanged.
        if chosen_result is None and adaptive_fps and mode == "artwork" and short_local_clip:
            for dither_name in ("burkes", "sierra2"):
                total_passes += 1
                quality_outputs, quality_sizes, quality_geom = _encode_artwork_dither_candidate(
                    path, work, start_size, requested_fps, fit, zoom, pan_x, pan_y,
                    start, duration, dither_name, matrix=matrix, tint=tint,
                )
                compression_losses = None
                if max(quality_sizes) > limit:
                    compressed = _fit_artwork_gifs(quality_outputs, limit)
                    if compressed is None:
                        continue
                    quality_outputs, compression_losses = compressed
                    quality_sizes = list(map(len, quality_outputs))
                chosen_result = {
                    "canvas": start_size, "colors": 256, "outputs": quality_outputs,
                    "sizes": quality_sizes, "geom": quality_geom, "resize_steps": 0,
                    "passes": total_passes, "palette_mode": "shared",
                    "dither_mode": dither_name,
                }
                if compression_losses is not None:
                    chosen_result["compression_losses"] = compression_losses
                chosen_fps = requested_fps
                break

        # If the quality rescue cannot keep source FPS, still try local palettes
        # at that same FPS before sacrificing motion. Non-Guide modes keep their
        # existing local-palette-first policy.
        if chosen_result is None:
            requested_adaptive = try_adaptive_at(requested_fps)
            if requested_adaptive is not None:
                candidate_results.append((requested_adaptive, requested_fps))
                if (
                    not adaptive_fps
                    or mode != "artwork"
                    or int(requested_adaptive["colors"]) >= PROTECT_COLOR_TARGET
                ):
                    chosen_result = requested_adaptive
                    chosen_fps = requested_fps

        tried_lower_adaptive = False

        # Protect-colors fast path for short non-Guide clips. Guide already ran
        # the full requested-FPS shared search above, so repeating a 256-only
        # shared probe here would just waste an encode.
        if chosen_result is None and adaptive_fps and short_local_clip and mode not in GUIDE_CROP_MODES:
            total_passes += 1
            quick_outputs, quick_sizes, quick_geom, _ = _encode_candidate(
                path, work, mode, start_size, requested_fps, fit, zoom, pan_x, pan_y,
                start, duration, 256, matrix=matrix, tint=tint,
            )
            if max(quick_sizes) <= limit:
                chosen_result = {
                    "canvas": start_size, "colors": 256, "outputs": quick_outputs,
                    "sizes": quick_sizes, "geom": quick_geom, "resize_steps": 0,
                    "passes": total_passes, "palette_mode": "shared",
                }
                chosen_fps = requested_fps
            else:
                if artwork_requested_full is not None:
                    compressed = _fit_artwork_gifs(artwork_requested_full["outputs"], limit)
                    if compressed is not None:
                        fitted, losses = compressed
                        chosen_result = {
                            **artwork_requested_full, "outputs": fitted,
                            "sizes": list(map(len, fitted)), "passes": total_passes,
                            "compression_losses": losses,
                        }
                        chosen_fps = requested_fps
                tried_lower_adaptive = True
                for fps_value in fps_values[1:]:
                    if chosen_result is not None:
                        break
                    adaptive_result = try_adaptive_at(fps_value)
                    if adaptive_result is not None:
                        candidate_results.append((adaptive_result, fps_value))
                        if (
                            mode != "artwork"
                            or int(adaptive_result["colors"]) >= PROTECT_COLOR_TARGET
                            or fps_value == fps_values[-1]
                        ):
                            chosen_result = adaptive_result
                            chosen_fps = fps_value
                            break

        # 3) Requested-FPS shared search. Long Workshop clips often retain a
        # large shared palette and look excellent, so keep their motion rather
        # than lowering FPS merely to force local palettes.
        if (
            chosen_result is None
            and ((not adaptive_fps) or requested_fps <= 36.0)
            and not (adaptive_fps and mode in GUIDE_CROP_MODES)
            and (short_local_clip or mode != "artwork" or not adaptive_fps)
        ):
            requested_shared = _search_at_fps(
                path, work, mode, limit,
                start_size=start_size, floor_size=floor_size, fps=requested_fps,
                fit=fit, zoom=zoom, pan_x=pan_x, pan_y=pan_y, start=start, duration=duration,
                min_colors=search_color_floor if (adaptive_fps or mode in GUIDE_CROP_MODES) else 16, matrix=matrix, tint=tint,
            )
            if requested_shared is not None:
                total_passes += int(requested_shared.get("passes", 0))
                candidate_results.append((requested_shared, requested_fps))
                if (not adaptive_fps) or int(requested_shared["colors"]) >= healthy_shared_floor:
                    chosen_result = requested_shared
                    chosen_fps = requested_fps

        # 4) Remaining Protect-colors fallback. Skip local-FPS retries when the
        # short-clip fast path already exhausted them.
        if chosen_result is None and adaptive_fps:
            for fps_value in fps_values[1:]:
                if not tried_lower_adaptive:
                    adaptive_result = try_adaptive_at(fps_value)
                    if adaptive_result is not None:
                        candidate_results.append((adaptive_result, fps_value))
                        if (
                            mode != "artwork"
                            or int(adaptive_result["colors"]) >= PROTECT_COLOR_TARGET
                            or fps_value == fps_values[-1]
                        ):
                            chosen_result = adaptive_result
                            chosen_fps = fps_value
                            break

                # Fixed Guide canvases prioritize local color palettes. Try the
                # remaining adaptive FPS options before paying for any shared-
                # palette search; a display-sized full-color result is generally
                # better than a larger, visibly flattened Guide thumbnail.
                if mode in GUIDE_CROP_MODES:
                    continue

                # For very high requested FPS, Protect colors deliberately
                # tries the adaptive lower-rate options first. Only if none fit
                # do we spend time on a shared-palette fallback at the final rate.
                if requested_fps > 36.0 and fps_value != fps_values[-1]:
                    continue
                result = _search_at_fps(
                    path, work, mode, limit,
                    start_size=start_size, floor_size=floor_size, fps=fps_value,
                    fit=fit, zoom=zoom, pan_x=pan_x, pan_y=pan_y, start=start, duration=duration,
                    min_colors=search_color_floor, matrix=matrix, tint=tint,
                )
                if result is None:
                    continue
                total_passes += int(result.get("passes", 0))
                candidate_results.append((result, fps_value))
                if int(result["colors"]) >= balanced_color_floor:
                    chosen_result = result
                    chosen_fps = fps_value
                    break

        if chosen_result is None and candidate_results:
            chosen_result, chosen_fps = max(
                candidate_results,
                key=lambda item: _fallback_score(item[0], item[1], requested_fps, start_size),
            )

        if (
            mode == "artwork"
            and chosen_result is not None
            and not (
                chosen_result.get("palette_mode") == "adaptive"
                and int(chosen_result["colors"]) == 256
            )
        ):
            side = next(
                (value for fps_value, value in artwork_side_adaptive.items() if abs(fps_value - chosen_fps) < 0.01),
                None,
            )
            if side is not None:
                chosen_result["outputs"][1], chosen_result["sizes"][1] = side
                chosen_result["output_palette_modes"] = [chosen_result.get("palette_mode", "shared"), "adaptive"]
                chosen_result["output_colors"] = [int(chosen_result["colors"]), 256]

    if chosen_result is None:
        adaptive_note = " or enable Protect colors" if not adaptive_fps else ""
        raise MediaError(
            f"Could not fit this clip under {limit:,} bytes per GIF at the selected settings. "
            f"Trim the clip, lower the frame height/FPS{adaptive_note}."
        )

    canvas = chosen_result["canvas"]
    colors = int(chosen_result["colors"])
    outputs = chosen_result["outputs"]
    geom = chosen_result["geom"]
    size_index = int(chosen_result["resize_steps"])
    total_passes = max(total_passes, int(chosen_result.get("passes", 0)))

    patched = [_steam_patch(data) for data in outputs]
    if mode == "guide_long":
        names = ["long_guide.gif"]
    elif mode == "guide_square":
        names = ["guide.gif"]
    elif mode == "single":
        names = ["single.gif"]
    elif mode == "optimize":
        names = ["optimized.gif"]
    else:
        names = [f"{i+1}.gif" for i in range(len(outputs))]
    fps_adjusted = abs(chosen_fps - requested_fps) > 0.01

    palette_mode = chosen_result.get("palette_mode", "shared")
    output_palette_modes = chosen_result.get("output_palette_modes", [palette_mode] * len(outputs))
    output_colors = chosen_result.get("output_colors", [colors] * len(outputs))
    dither_mode = chosen_result.get("dither_mode")
    palette_scope = chosen_result.get("palette_scope")
    if palette_mode == "adaptive":
        scope_note = " per slice" if palette_scope == "per-slice" else ""
        quality_mode = f"FFmpeg adaptive per-frame · {colors} colors/frame{scope_note} · {chosen_fps:g} FPS"
        engine_name = "FFmpeg adaptive per-frame"
    else:
        dither_note = f" · {dither_mode} dither" if dither_mode else ""
        quality_mode = f"FFmpeg shared palette{dither_note} · {colors} colors · {chosen_fps:g} FPS"
        engine_name = "FFmpeg shared-palette"
    if output_palette_modes != [palette_mode] * len(outputs) or output_colors != [colors] * len(outputs):
        quality_mode += " · companion adaptive 256 colors/frame"
    if fps_adjusted:
        quality_mode += f" (from {requested_fps:g})"
    compression_losses = chosen_result.get("compression_losses", [0] * len(outputs))
    if "compression_losses" in chosen_result:
        quality_mode += " · mild compression" if any(compression_losses) else " · lossless compression"

    meta = {
        "engine": engine_name,
        "source_dimensions": [info["width"], info["height"]],
        "working_dimensions": list(canvas),
        "source_fps": source_fps,
        "user_requested_fps": user_requested_fps,
        "requested_fps": requested_fps,
        "fps_capped_for_gif": fps_capped_for_gif,
        "gif_max_fps": GIF_MAX_FPS,
        "fps": chosen_fps,
        "fps_adjusted": fps_adjusted,
        "adaptive_fps": bool(adaptive_fps),
        "palette_mode": palette_mode,
        "palette_scope": palette_scope,
        "dither_mode": dither_mode,
        "output_palette_modes": output_palette_modes,
        "output_colors": output_colors,
        "compression_losses": compression_losses,
        "color_matrix": matrix,
        "color_matrix_reason": info.get("color_matrix_reason"),
        "source_duration": source_duration,
        "start": start,
        "end": end,
        "duration": duration,
        "frame_height_setting": int(frame_height or 0),
        "fit": fit,
        "zoom": zoom,
        "pan_x": pan_x,
        "pan_y": pan_y,
        "colors": colors,
        "sizes": [len(p) for p in patched],
        "quality_mode": quality_mode,
        "exact": False,
        "patched": True,
        "output_names": names,
        "limit": limit,
        "passes": total_passes,
        "resize_steps": size_index,
        "geometry": {k: v for k, v in geom.items() if k != "boxes"},
    }
    return _zip_outputs(patched, names), meta
