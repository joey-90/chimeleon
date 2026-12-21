"""Turn a GIF, PNG, JPEG or short video into the doorbell's animation format.

The doorbell wants one PNG that is a horizontal strip of 240x240 frames, under 1 MB.
The frame count and total duration are stored separately in the doorbell's display settings.
"""
import json
import os
import subprocess

FRAME = 240
MAX_BYTES = 1048576 - 8192     # the doorbell's whitelist limit, with a little headroom
MAX_FRAMES = 60              # the doorbell already holds a 57-frame strip from Protect
STILL_MS = 1000                # duration written for a single-frame image


class ImageError(Exception):
    pass


def _run(cmd, timeout=120):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ImageError("Processing the image took too long.")
    except FileNotFoundError:
        raise ImageError("ffmpeg is not installed in this container.")
    if r.returncode != 0:
        raise ImageError("That file could not be read as an image or video.")
    return r.stdout


def probe(path):
    """Return {'width', 'height', 'duration'}; duration is 0 for a still picture."""
    out = _run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration", "-of", "json", str(path)], 30)
    try:
        data = json.loads(out)
        stream = data["streams"][0]
        width, height = int(stream["width"]), int(stream["height"])
    except (ValueError, KeyError, IndexError):
        raise ImageError("That file has no picture in it.")
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    return {"width": width, "height": height, "duration": 0.0 if duration <= 0.2 else round(duration, 2)}


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _fit_filter(fit):
    if fit == "contain":
        return (f"scale={FRAME}:{FRAME}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={FRAME}:{FRAME}:(ow-iw)/2:(oh-ih)/2:color=black")
    return f"scale={FRAME}:{FRAME}:force_original_aspect_ratio=increase:flags=lanczos,crop={FRAME}:{FRAME}"


def _render(src, dst, start, length, frames, fit, colors):
    chain = [f"fps={frames / length:.5f}"] if frames > 1 else []
    chain += [_fit_filter(fit), "format=rgb24", f"tile={frames}x1"]
    graph = (",".join(chain) + ",split[a][b];"
             f"[a]palettegen=max_colors={colors}:stats_mode=full[p];"
             "[b][p]paletteuse=dither=bayer:bayer_scale=3")
    cmd = ["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", str(src)]
    if frames > 1:
        # Stopping half a frame early makes the frame count exact despite rounding.
        cmd += ["-t", f"{length - 0.5 * length / frames:.4f}"]
    cmd += ["-an", "-vf", graph, "-frames:v", "1", "-f", "image2", "-c:v", "png", str(dst)]
    _run(cmd)
    return os.path.getsize(dst)


def convert(src, dst, start=0.0, length=3.0, fps=10.0, fit="cover", max_frames=MAX_FRAMES):
    """Write the strip to dst. Returns {'frames', 'fps', 'length', 'duration_ms', 'bytes', 'still'}."""
    info = probe(src)
    total = info["duration"]
    fit = "contain" if fit == "contain" else "cover"
    if total == 0:  # still picture
        size = None
        for colors in (256, 128, 64):
            size = _render(src, dst, 0.0, 1.0, 1, fit, colors)
            if size <= MAX_BYTES:
                return {"frames": 1, "fps": 1.0, "length": 0.0, "duration_ms": STILL_MS, "bytes": size, "still": True}
        raise ImageError("That picture is too detailed to fit the doorbell's 1 MB limit.")
    start = _clamp(float(start), 0.0, max(0.0, total - 0.3))
    length = _clamp(float(length), 0.3, total - start)
    fps = _clamp(float(fps), 1.0, 20.0)
    frames = int(_clamp(round(length * fps), 1, max_frames))
    for shrink in (1.0, 0.75, 0.55, 0.4):
        n = max(1, round(frames * shrink))
        for colors in (128, 64, 32):
            size = _render(src, dst, start, length, n, fit, colors)
            if size <= MAX_BYTES:
                return {"frames": n, "fps": round(n / length, 2), "length": round(length, 2),
                        "duration_ms": int(round(length * 1000)), "bytes": size, "still": False}
    raise ImageError("That animation could not be made small enough for the doorbell's 1 MB limit. "
                     "Try a shorter length or a lower frame rate.")
