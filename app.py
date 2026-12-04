import base64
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

_YT_CLIENTS = ["android", "tv", "web_safari", "ios", "web"]


def _cookies_path():
    raw = os.environ.get("YT_COOKIES_B64", "").strip()
    if not raw:
        return None
    try:
        data = base64.b64decode(raw)
    except Exception:
        return None
    path = os.path.join(tempfile.gettempdir(), "yt-cookies.txt")
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def _ydl_opts(extra=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "extractor_args": {"youtube": {"player_client": _YT_CLIENTS}},
    }
    try:
        opts["impersonate"] = "chrome"
    except Exception:
        pass
    cookies = _cookies_path()
    if cookies:
        opts["cookiefile"] = cookies
    if extra:
        opts.update(extra)
    return opts


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/info")
def info(url: str = Query(..., min_length=8, max_length=2000)):
    try:
        import yt_dlp

        with yt_dlp.YoutubeDL(_ydl_opts()) as ydl:
            data = ydl.extract_info(url, download=False)
        return {
            "ok": True,
            "title": data.get("title"),
            "duration": data.get("duration"),
            "thumbnail": data.get("thumbnail"),
            "is_live": bool(data.get("is_live")),
            "webpage_url": data.get("webpage_url"),
        }
    except Exception as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)[:300]})


@app.get("/fetch")
def fetch(url: str = Query(..., min_length=8, max_length=2000)):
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
            "--extractor-args",
            "youtube:player_client=" + ",".join(_YT_CLIENTS),
            "--impersonate",
            "chrome",
            "-o",
            outtmpl,
        ]
        cookies = _cookies_path()
        if cookies:
            cmd += ["--cookies", cookies]
        cmd.append(url)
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
