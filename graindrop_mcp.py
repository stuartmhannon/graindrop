#!/usr/bin/env python3
"""
graindrop_mcp.py — MCP server for Graindrop audio capture pipeline.

Provides tools + resources over HTTP SSE transport so any agent (Hermes,
Claude, etc.) can discover and consume processed voice recordings.

Usage:
  python3 graindrop_mcp.py [--port 8648] [--dir ~/grain/reference/graindrop]

Requires: Python 3.10+, mcp[cli]
"""

import argparse
import asyncio
import json
import os
import threading
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Audio

# ── Config ───────────────────────────────────────────────────────────────────
DEFAULT_PORT = 8648
DEFAULT_DATA_DIR = os.path.expanduser("~/grain/reference/graindrop")
WATCH_DIR = os.path.expanduser("~/Dropbox/graindrop")
WATCHER_SCRIPT = os.path.expanduser("~/grain/reference/graindrop/graindrop_watcher.py")

# Set after arg parsing in main()
ARGS = None
DATA_DIR: Path = None
MANIFEST_PATH: Path = None
AUDIO_DIR: Path = None
TRANSCRIPT_DIR: Path = None

# ── Manifest helpers ─────────────────────────────────────────────────────────


def load_manifest() -> list[dict]:
    if MANIFEST_PATH and MANIFEST_PATH.exists():
        with open(MANIFEST_PATH) as f:
            data = json.load(f)
            if isinstance(data, list):
                return sorted(data, key=lambda r: r.get("processed_at", ""), reverse=True)
    return []


def save_manifest(recordings: list[dict]):
    tmp = MANIFEST_PATH.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(recordings, f, indent=2)
    tmp.rename(MANIFEST_PATH)


def get_recording(rid: str) -> dict | None:
    for r in load_manifest():
        if r["id"] == rid:
            return r
    return None


def audio_path_for(rec: dict) -> Path:
    return AUDIO_DIR / rec.get("audio_file", "")


def transcript_path_for(rec: dict) -> Path:
    return TRANSCRIPT_DIR / rec.get("transcript_file", "")


# ── Tool implementations ─────────────────────────────────────────────────────


def tool_graindrop_list(limit: int = 50) -> str:
    """List all recordings, newest first."""
    recordings = load_manifest()[:limit]
    return json.dumps(_clean_for_list(recordings), indent=2)


def tool_graindrop_list_unread(limit: int = 50) -> str:
    """List only unacknowledged recordings, newest first."""
    recordings = [r for r in load_manifest() if not r.get("acked", False)][:limit]
    return json.dumps(_clean_for_list(recordings), indent=2)


def _clean_for_list(recordings: list[dict]) -> list[dict]:
    """Strip internal fields; expose only what an agent needs."""
    return [
        {
            "id": r["id"],
            "slug": r.get("slug", ""),
            "source_file": r.get("source_file", ""),
            "recorded_at": r.get("recorded_at", ""),
            "processed_at": r.get("processed_at", ""),
            "duration_sec": r.get("duration_sec"),
            "has_transcript": r.get("has_transcript", False),
            "audio_size_bytes": r.get("audio_size_bytes"),
            "acked": r.get("acked", False),
        }
        for r in recordings
    ]


def tool_graindrop_get_transcript(recording_id: str) -> str:
    """Get the full transcript text for a recording by ID."""
    rec = get_recording(recording_id)
    if not rec:
        return json.dumps({"error": f"Recording '{recording_id}' not found"})
    tpath = transcript_path_for(rec)
    if not tpath.exists():
        return json.dumps({"error": "Transcript file not found on disk"})
    return json.dumps({
        "id": recording_id,
        "transcript_text": tpath.read_text(),
        "transcript_model": rec.get("transcript_model", ""),
    }, indent=2)


def tool_graindrop_get_audio(recording_id: str):
    """Get the audio data for a recording by ID. Returns binary audio."""
    rec = get_recording(recording_id)
    if not rec:
        return json.dumps({"error": f"Recording '{recording_id}' not found"})
    apath = audio_path_for(rec)
    if not apath.exists():
        return json.dumps({"error": "Audio file not found on disk"})
    # Return Audio helper — FastMCP converts this to AudioContent (base64 binary)
    return Audio(path=apath)


def tool_graindrop_ack(recording_id: str) -> str:
    """Mark a recording as acknowledged/read."""
    recordings = load_manifest()
    rec = get_recording(recording_id)
    if not rec:
        return json.dumps({"error": f"Recording '{recording_id}' not found"})
    rec["acked"] = True
    remaining = [r for r in recordings if r["id"] != recording_id]
    remaining.append(rec)
    save_manifest(sorted(remaining, key=lambda r: r.get("processed_at", ""), reverse=True))
    return json.dumps({
        "id": recording_id,
        "slug": rec.get("slug", ""),
        "acked": True,
    }, indent=2)


def tool_graindrop_stats() -> str:
    """Summary statistics for the graindrop library."""
    recordings = load_manifest()
    total = len(recordings)
    unread = sum(1 for r in recordings if not r.get("acked", False))
    total_bytes = sum(r.get("audio_size_bytes", 0) for r in recordings)
    oldest = recordings[-1]["id"] if recordings else None
    newest = recordings[0]["id"] if recordings else None
    return json.dumps({
        "total_recordings": total,
        "unread": unread,
        "total_audio_bytes": total_bytes,
        "oldest": oldest,
        "newest": newest,
    }, indent=2)


# ── Notification push endpoint ───────────────────────────────────────────────
#
# The graindrop watcher (or any external process) can POST to
#   /notify/new-recording/<recording_id>
# to trigger a graindrop/new_recording SSE push to all connected clients.
#
# We track connected SSE sessions via FastMCP's session manager and send
# the notification through the MCP protocol.

_notify_warmer: list[str] = []  # notifications buffered before sessions attach


def main():
    global ARGS, DATA_DIR, MANIFEST_PATH, AUDIO_DIR, TRANSCRIPT_DIR
    ARGS = parse_args()

    DATA_DIR = Path(ARGS.dir)
    AUDIO_DIR = DATA_DIR / "audio"
    TRANSCRIPT_DIR = DATA_DIR / "transcripts"
    MANIFEST_PATH = DATA_DIR / "manifest.json"

    for d in [AUDIO_DIR, TRANSCRIPT_DIR, DATA_DIR / "_archive"]:
        d.mkdir(parents=True, exist_ok=True)

    # Ensure manifest exists
    if not MANIFEST_PATH.exists():
        save_manifest([])

    # Create the FastMCP app
    app = FastMCP(
        "graindrop",
        host="127.0.0.1",
        port=ARGS.port,
        log_level="WARNING",
    )

    # Register all tools
    app.tool(name="graindrop_list", description=tool_graindrop_list.__doc__)(tool_graindrop_list)
    app.tool(name="graindrop_list_unread", description=tool_graindrop_list_unread.__doc__)(tool_graindrop_list_unread)
    app.tool(name="graindrop_get_transcript", description=tool_graindrop_get_transcript.__doc__)(tool_graindrop_get_transcript)
    app.tool(name="graindrop_get_audio", description=tool_graindrop_get_audio.__doc__)(tool_graindrop_get_audio)
    app.tool(name="graindrop_ack", description=tool_graindrop_ack.__doc__)(tool_graindrop_ack)
    app.tool(name="graindrop_stats", description=tool_graindrop_stats.__doc__)(tool_graindrop_stats)

    # Add custom Starlette route for notification push
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def notify_handler(request):
        """Handle POST /notify/new-recording/<recording_id>."""
        recording_id = request.path_params.get("recording_id", "")
        if not recording_id:
            return JSONResponse({"error": "recording_id required"}, status_code=400)

        # Check the recording exists
        rec = get_recording(recording_id)
        if not rec:
            return JSONResponse({"error": f"Recording '{recording_id}' not found"}, status_code=404)

        # Send notification via the MCP server's session manager
        # The session_manager has a `send_notification` method that broadcasts
        # to all connected SSE sessions
        sm = app.session_manager
        if sm is not None and hasattr(sm, "send_notification"):
            from mcp.types import JSONRPCMessage, Notification
            msg = JSONRPCMessage(
                Notification(
                    method="notifications/graindrop/new_recording",
                    params={"recording_id": recording_id},
                )
            )
            await sm.send_notification(msg)
            return JSONResponse({"status": "notified", "recording_id": recording_id})
        else:
            # Buffer until a session attaches
            _notify_warmer.append(recording_id)
            return JSONResponse({"status": "buffered", "recording_id": recording_id})

    # Wire the custom route into the SSE app's router
    sse_app = app.sse_app()
    sse_app.routes.append(
        Route("/notify/new-recording/{recording_id:str}", endpoint=notify_handler, methods=["POST"])
    )

    # Start background directory watchdog in a daemon thread
    def watch_directory():
        """Poll watch directory for new audio files every 30 seconds."""
        watch_dir = WATCH_DIR
        if not watch_dir or not os.path.isdir(watch_dir):
            return
        while True:
            time.sleep(30)
            try:
                known = {r["source_file"] for r in load_manifest()}
                for f in sorted(os.listdir(watch_dir)):
                    fpath = os.path.join(watch_dir, f)
                    if not os.path.isfile(fpath):
                        continue
                    ext = os.path.splitext(f)[1].lower()
                    if ext not in {".m4a", ".wav", ".mp3"}:
                        continue
                    if f in known:
                        continue
                    print(f"[graindrop-mcp] Watchdir detected: {f}", flush=True)
                    result = subprocess.run(
                        [sys.executable, WATCHER_SCRIPT],
                        capture_output=True, text=True, timeout=600,
                    )
                    if result.returncode == 0:
                        output = result.stdout.strip()
                        if output:
                            print(output, flush=True)
                    else:
                        print(f"[graindrop-mcp] Watcher failed: {result.stderr}", flush=True)
            except Exception as e:
                print(f"[graindrop-mcp] Watch loop error: {e}", flush=True)

    t = threading.Thread(target=watch_directory, daemon=True)
    t.start()
    print(f"[graindrop-mcp] Data dir: {DATA_DIR}", flush=True)
    print(f"[graindrop-mcp] SSE: http://127.0.0.1:{ARGS.port}/sse", flush=True)
    print(f"[graindrop-mcp] Tools: graindrop_list, graindrop_list_unread, graindrop_get_transcript, graindrop_get_audio, graindrop_ack, graindrop_stats", flush=True)
    print(f"[graindrop-mcp] Notify: POST http://127.0.0.1:{ARGS.port}/notify/new-recording/<id>", flush=True)
    print(f"[graindrop-mcp] Push: notifications/graindrop/new_recording (via SSE)", flush=True)

    app.run(transport="sse")


def parse_args():
    parser = argparse.ArgumentParser(description="Graindrop MCP Server")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="HTTP SSE port")
    parser.add_argument(
        "--dir",
        type=str,
        default=DEFAULT_DATA_DIR,
        help="Graindrop data directory",
    )
    return parser.parse_args()


if __name__ == "__main__":
    main()
