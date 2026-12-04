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

# Clientes de YouTube alternativos: desde IPs de centros de datos el cliente
# web normal suele recibir «Sign in to confirm you're not a bot»; estos
# clientes alternos suelen pasar sin cookies.
_YT_CLIENTS = ["android", "tv", "web_safari", "ios", "web"]


def _cookies_path():
    """Si existe la variable YT_COOKIES_B64 (cookies.txt en base64), la escribe
    a un archivo temporal y devuelve su ruta; si no, None."""
    raw = os.environ.get("YT_COOKIES_B64", "").strip()
    if not raw:
        return None
    try:
        data = base64.b64decode(raw)
    except Exception:  # noqa: BLE001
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
    }
    # En máquinas cuya IP no está bloqueada por YouTube (ZEUX_PLAIN=1) el
    # cliente normal funciona; los clientes alternos + impersonate son el
    # plan B para IPs de centros de datos (Render).
    if os.environ.get("ZEUX_PLAIN") != "1":
        opts["extractor_args"] = {"youtube": {"player_client": _YT_CLIENTS}}
        opts["impersonate"] = "chrome"
    cookies = _cookies_path()
    if cookies:
        opts["cookiefile"] = cookies
    if extra:
        opts.update(extra)
    return opts


@app.get("/health")
def health():
    return {"ok": True}


# --- Descubrimiento dinámico -------------------------------------------------
# La página pública no conoce la dirección del servidor activo (el túnel
# gratuito cambia de URL); la consulta aquí. El vigilante de la máquina
# principal registra su URL actual con una clave compartida.
_CURRENT = {"url": ""}


@app.post("/register")
def register(payload: dict):
    key = os.environ.get("ZEUX_REGISTER_KEY", "")
    if not key or payload.get("key") != key:
        return JSONResponse(status_code=403, content={"ok": False})
    url = str(payload.get("url", "")).strip().rstrip("/")
    if not url.startswith("https://"):
        return JSONResponse(status_code=400, content={"ok": False})
    _CURRENT["url"] = url
    return {"ok": True, "url": url}


@app.get("/backend-url")
def backend_url():
    return {"ok": True, "url": _CURRENT["url"]}


@app.get("/info")
def info(url: str = Query(..., min_length=8, max_length=2000)):
    """Lee la información de un video publicado (YouTube/Facebook) sin descargarlo."""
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
            "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best",
            "--merge-output-format",
            "mp4",
            "--no-playlist",
            "-o",
            outtmpl,
        ]
        if os.environ.get("ZEUX_PLAIN") != "1":
            cmd += [
                "--extractor-args",
                "youtube:player_client=" + ",".join(_YT_CLIENTS),
                "--impersonate",
                "chrome",
            ]
        else:
            # En esta máquina hay Node: con él yt-dlp resuelve los formatos
            # completos de YouTube (sin él solo ofrece formatos parciales).
            cmd += ["--js-runtimes", "node"]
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
