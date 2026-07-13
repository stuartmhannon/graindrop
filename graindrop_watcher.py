#!/usr/bin/env python3
"""
graindrop_watcher.py — Graindrop capture pipeline (input side).

Watches ~/Dropbox/graindrop/ for new audio files (.m4a, .wav, .mp3).
When a new file appears:
  1. Copy to /audio/{slug}.{ext}
  2. Transcribe via whisper.cpp → /transcripts/{slug}.txt
  3. Move original to /_archive/{original_name}
  4. Append to manifest.json
  5. Notify the MCP server

Runs as a no_agent cron script. Silent when nothing new to process.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# ── Config ───────────────────────────────────────────────────────────────────
WATCH_DIR = Path.home() / "Dropbox" / "graindrop"
DATA_DIR = Path.home() / "grain" / "reference" / "graindrop"

AUDIO_DIR = DATA_DIR / "audio"
TRANSCRIPT_DIR = DATA_DIR / "transcripts"
ARCHIVE_DIR = DATA_DIR / "_archive"
MANIFEST_PATH = DATA_DIR / "manifest.json"
LOCK_FILE = DATA_DIR / ".watcher.lock"

# Whisper.cpp paths
WHISPER_DIR = Path("/Volumes/Mini_1Tb/Projects/infrastructure/hermes/whisper.cpp")
WHISPER_CLI = WHISPER_DIR / "build" / "bin" / "whisper-cli"
WHISPER_MODEL = WHISPER_DIR / "models" / "ggml-base.en.bin"
os.environ["DYLD_LIBRARY_PATH"] = str(WHISPER_DIR / "build" / "bin")

ALLOWED_EXT = {".m4a", ".wav", ".mp3"}
MCP_PORT = 8648

# Ensure data dirs exist
for d in [AUDIO_DIR, TRANSCRIPT_DIR, ARCHIVE_DIR]:
    d.mkdir(parents=True, exist_ok=True)


# ── Helpers ──────────────────────────────────────────────────────────────────


def log(msg):
    print(f"[graindrop] {msg}", flush=True)


def slug_from_filename(name: str) -> str:
    """Derive a readable slug from the source filename.
    
    Strips 'New Recording N' prefix, date-stamps, falls back to source stem.
    """
    stem = Path(name).stem
    # Strip common prefixes
    for prefix in ["New Recording ", "Recording ", "Voice Memo ", "graindrop_New Recording ", "graindrop_Recording "]:
        if stem.startswith(prefix):
            rest = stem[len(prefix):].strip()
            # If what remains is purely numeric, it's meaningless — drop it
            if rest and not rest.isdigit():
                stem = rest
            break
    # Clean up: lowercase, replace spaces/special chars with hyphens
    slug = "".join(c if c.isalnum() else "-" for c in stem).strip("-").lower()
    # Collapse multiple hyphens
    while "--" in slug:
        slug = slug.replace("--", "-")
    # If slug is empty or just a number, use date-stamp
    if not slug or slug.isdigit():
        slug = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    return slug


def get_lock() -> bool:
    if LOCK_FILE.exists():
        age = time.time() - LOCK_FILE.stat().st_mtime
        if age < 1800:
            return False
        log(f"Stale lock removed (age: {age:.0f}s)")
        LOCK_FILE.unlink()
    LOCK_FILE.touch()
    return True


def release_lock():
    if LOCK_FILE.exists():
        LOCK_FILE.unlink()


def load_manifest() -> list[dict]:
    if MANIFEST_PATH.exists():
        with open(MANIFEST_PATH) as f:
            data = json.load(f)
            if isinstance(data, list):
                return data
    return []


def save_manifest(recordings: list[dict]):
    tmp = MANIFEST_PATH.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(recordings, f, indent=2)
    tmp.rename(MANIFEST_PATH)


def find_new_file() -> Path | None:
    """Find the oldest unprocessed audio file in the watch dir."""
    if not WATCH_DIR.exists():
        return None
    candidates = sorted(
        WATCH_DIR.iterdir(),
        key=lambda p: p.stat().st_mtime if p.is_file() else float("inf"),
    )
    for f in candidates:
        if f.is_file() and f.suffix.lower() in ALLOWED_EXT:
            return f
    return None


def get_audio_duration_sec(path: Path) -> int | None:
    """Try to get audio duration via ffprobe. Returns None on failure."""
    try:
        cmd = [
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration", "-of", "csv=p=0",
            str(path),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0 and result.stdout.strip():
            return int(float(result.stdout.strip()))
    except Exception:
        pass
    return None


def notify_mcp(recording_id: str):
    """Send a notification to the MCP server about the new recording.
    
    The MCP server can reinject this as a tool notification to connected clients.
    We just touch it here; actual MCP notification delivery is handled by
    the server's SSE stream.
    """
    # For now, the MCP server picks up new recordings on manifest reload.
    # A future enhancement could POST to a command endpoint.
    pass


# ── Pipeline ─────────────────────────────────────────────────────────────────


def process_file(src: Path):
    """Process one audio file through the pipeline."""
    slug = slug_from_filename(src.name)
    ext = src.suffix.lower()
    audio_name = f"{slug}{ext}"
    transcript_name = f"{slug}.txt"

    log(f"Processing: {src.name} → slug: {slug}")

    # 1. Copy to audio storage
    audio_dest = AUDIO_DIR / audio_name
    subprocess.run(["cp", str(src), str(audio_dest)], check=True)
    log(f"Copied to: {audio_dest}")

    # 2. Transcribe via whisper.cpp
    # For WAV files, whisper can read directly. For M4A/MP3, convert first.
    wav_path = audio_dest
    if ext != ".wav":
        wav_tmp = Path("/tmp") / f"graindrop_{slug}.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(audio_dest), "-ar", "16000", "-ac", "1",
             "-c:a", "pcm_s16le", str(wav_tmp)],
            capture_output=True, text=True, timeout=300,
        )
        wav_path = wav_tmp

    output_base = Path("/tmp") / f"graindrop_{slug}"
    subprocess.run(
        [str(WHISPER_CLI), "-m", str(WHISPER_MODEL), "-f", str(wav_path),
         "-otxt", "-of", str(output_base)],
        capture_output=True, text=True, timeout=1200,
    )

    transcript_path = Path(str(output_base) + ".txt")
    if transcript_path.exists():
        # Copy transcript to storage
        subprocess.run(["cp", str(transcript_path), str(TRANSCRIPT_DIR / transcript_name)], check=True)
        lines = transcript_path.read_text().splitlines()
        log(f"Transcribed ({len(lines)} lines): {TRANSCRIPT_DIR / transcript_name}")

        # Clean up temp transcript
        transcript_path.unlink(missing_ok=True)
    else:
        log("Warning: whisper did not produce output")
        # Write an empty transcript
        (TRANSCRIPT_DIR / transcript_name).write_text("")

    # Clean up temp WAV
    if ext != ".wav":
        wav_path.unlink(missing_ok=True)

    # 3. Move original to archive — capture mtime before rename
    source_mtime = src.stat().st_mtime
    archive_dest = ARCHIVE_DIR / src.name
    src.rename(archive_dest)
    log(f"Archived: {archive_dest}")

    # 4. Get metadata
    duration = get_audio_duration_sec(audio_dest)
    size = audio_dest.stat().st_size

    # 5. Append to manifest
    recordings = load_manifest()
    recordings.append({
        "id": slug,
        "slug": slug,
        "source_file": src.name,
        "recorded_at": datetime.fromtimestamp(source_mtime).isoformat(),
        "processed_at": datetime.now().isoformat(),
        "duration_sec": duration,
        "has_transcript": (TRANSCRIPT_DIR / transcript_name).exists() and (TRANSCRIPT_DIR / transcript_name).stat().st_size > 0,
        "transcript_model": "whisper-base.en",
        "transcript_file": transcript_name,
        "audio_file": audio_name,
        "archive_file": src.name,
        "audio_size_bytes": size,
        "acked": False,
    })
    save_manifest(recordings)
    log(f"Added to manifest: {slug} (total: {len(recordings)})")

    # 6. Notify MCP server
    notify_mcp(slug)

    log(f"Done: {src.name}")


def main():
    if not get_lock():
        return

    try:
        audio_file = find_new_file()
        if audio_file:
            log(f"Found: {audio_file.name}")
            process_file(audio_file)
    finally:
        release_lock()


if __name__ == "__main__":
    main()
