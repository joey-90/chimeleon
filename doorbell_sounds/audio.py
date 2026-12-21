"""ffmpeg helpers: convert to the doorbell's format, trim/fade/gain, draw waveforms."""
import subprocess


class AudioError(Exception):
    pass


def _run(cmd, timeout=120):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise AudioError("Audio processing took too long.")
    except FileNotFoundError:
        raise AudioError("ffmpeg is not installed in this container.")
    if r.returncode != 0:
        raise AudioError("That file could not be read as audio.")
    return r.stdout


def duration(path):
    out = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)], 30)
    try:
        return round(float(out.strip()), 2)
    except ValueError:
        raise AudioError("That file could not be read as audio.")


def convert(src, dst, start=0.0, length=10.0, fade=0.0, gain_db=0.0, normalize=True, cap=11.0):
    """Write mono 44.1 kHz 16-bit WAV (no metadata chunks). Returns the clip length used."""
    total = duration(src)
    start = max(0.0, min(float(start), max(0.0, total - 0.3)))
    length = max(0.3, min(float(length), cap, total - start))
    filters = []
    if normalize:
        filters.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    if gain_db:
        filters.append(f"volume={float(gain_db):.1f}dB")
        if gain_db > 0:
            filters.append("alimiter=limit=0.95")
    if fade and float(fade) > 0:
        fade = min(float(fade), length)
        filters.append(f"afade=t=out:st={length - fade:.3f}:d={fade:.3f}")
    cmd = ["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{length:.3f}", "-vn"]
    if filters:
        cmd += ["-af", ",".join(filters)]
    cmd += ["-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", "-map_metadata", "-1",
            "-fflags", "+bitexact", "-flags:a", "+bitexact", "-f", "wav", str(dst)]
    _run(cmd)
    return length


def waveform(src, png):
    _run(["ffmpeg", "-y", "-i", str(src), "-filter_complex",
          "aformat=channel_layouts=mono,showwavespic=s=720x96:colors=#3a9a9c",
          "-frames:v", "1", str(png)], 60)
