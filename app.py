import os
import subprocess
import tempfile
import threading

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

app = FastAPI(title="Zeux Clip Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

_lock = threading.Lock()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/info")
def info(url: str = Query(..., min_length=8, max_length=2000)):
    """Lee la información de un video publicado (YouTube/Facebook) sin descargarlo."""
    try:
        import yt_dlp

        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True}) as ydl:
            data = ydl.extract_info(url, download=False)
        return {
            "ok": True,
            "title": data.get("title"),
            "duration": data.get("duration"),
            "thumbnail": data.get("thumbnail"),
            "is_live": bool(data.get("is_live")),
            "webpage_url": data.get("webpage_url"),
        }
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)[:300]})


@app.get("/fetch")
def fetch(url: str = Query(..., min_length=8, max_length=2000)):
    """Descarga el video (máx. 720p, MP4) y lo entrega al navegador con CORS abierto."""
    with _lock:
        tmpdir = tempfile.mkdtemp(prefix="zeux-")
        outtmpl = os.path.join(tmpdir, "video.%(ext)s")
        cmd = [
            "yt-dlp",
            "-f",
            "best[ext=mp4][height<=720]/best[height<=720]/best",
            "--merge-output-format",
            "mp4",
            "--no-playlist",
            "-o",
            outtmpl,
            url,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        files = [f for f in os.listdir(tmpdir) if f.startswith("video.")]
        if proc.returncode != 0 or not files:
            tail = (proc.stderr or proc.stdout or "")[-300:]
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "No se pudo descargar el video. " + tail},
            )
        path = os.path.join(tmpdir, files[0])
        return FileResponse(
            path,
            media_type="video/mp4",
            filename="zeux-video.mp4",
            headers={"Access-Control-Allow-Origin": "*"},
        )
