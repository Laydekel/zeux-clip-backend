import base64
import hashlib
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

app = FastAPI(title="Zeux Clip Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

_lock = threading.Lock()
_INFO_CACHE = {}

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
        "retries": 10,
        "extractor_retries": 5,
        "fragment_retries": 10,
        "retry_sleep": 1,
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


_CLIENT_RETRIES = [
    None,
    ["tv", "web"],
    ["android", "ios"],
    ["mweb", "web"],
    ["web", "tv"],
    ["ios", "android"],
    ["tv"],
    ["android"],
]


def _extract_info(url):
    """extract_info con reintentos ante el muro anti-bots de YouTube."""
    import yt_dlp

    last_exc = None
    for clients in _CLIENT_RETRIES:
        opts = _ydl_opts()
        if clients:
            ea = dict(opts.get("extractor_args") or {})
            yt = dict(ea.get("youtube") or {})
            yt["player_client"] = clients
            ea["youtube"] = yt
            opts["extractor_args"] = ea
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            time.sleep(1)
    raise last_exc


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


# --- Proxy hacia el servidor activo ------------------------------------------
# En Render (ZEUX_PROXY=1) las rutas de trabajo no se ejecutan localmente:
# se reenvían al servidor registrado (la máquina cuya IP YouTube no bloquea).
# Así el navegador solo habla con Render (dirección fija y sin pantallas
# intermedias de los túneles gratuitos) y Render habla con el servidor
# activo de servidor a servidor.
import json as _json
import urllib.error as _urlerr
import urllib.request as _urlreq


def _proxy_enabled() -> bool:
    return os.environ.get("ZEUX_PROXY") == "1"


def _proxy_json(request: Request, path: str, payload=None):
    base = _CURRENT["url"]
    if not base:
        return JSONResponse(status_code=503, content={"ok": False, "error": "El servidor de Zeux Clip no está disponible ahora mismo. Inténtalo en unos minutos."})
    qs = request.url.query
    url = base + path + (("?" + qs) if qs else "")
    headers = {}
    auth = request.headers.get("authorization")
    if auth:
        headers["Authorization"] = auth
    xff = request.headers.get("x-forwarded-for")
    if xff:
        headers["X-Forwarded-For"] = xff
    data = None
    if payload is not None:
        data = _json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = _urlreq.Request(url, data=data, headers=headers, method=request.method)
    try:
        with _urlreq.urlopen(req, timeout=180) as resp:
            return JSONResponse(status_code=resp.status, content=_json.loads(resp.read().decode() or "{}"))
    except _urlerr.HTTPError as exc:
        try:
            body = _json.loads(exc.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            body = {"ok": False, "error": "Error del servidor."}
        return JSONResponse(status_code=exc.code, content=body)
    except Exception:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"ok": False, "error": "El servidor de Zeux Clip no respondió. Inténtalo en unos minutos."})


def _proxy_stream(request: Request, path: str):
    base = _CURRENT["url"]
    if not base:
        return JSONResponse(status_code=503, content={"ok": False, "error": "El servidor de Zeux Clip no está disponible ahora mismo. Inténtalo en unos minutos."})
    qs = request.url.query
    url = base + path + (("?" + qs) if qs else "")
    headers = {}
    auth = request.headers.get("authorization")
    if auth:
        headers["Authorization"] = auth
    req = _urlreq.Request(url, headers=headers, method="GET")
    try:
        resp = _urlreq.urlopen(req, timeout=900)
    except _urlerr.HTTPError as exc:
        return JSONResponse(status_code=exc.code, content={"ok": False, "error": "El servidor no pudo descargar ese video."})
    except Exception:  # noqa: BLE001
        return JSONResponse(status_code=502, content={"ok": False, "error": "El servidor de Zeux Clip no respondió. Inténtalo en unos minutos."})

    def gen():
        while True:
            chunk = resp.read(262144)
            if not chunk:
                break
            yield chunk

    out_headers = {}
    length = resp.headers.get("Content-Length")
    if length:
        out_headers["Content-Length"] = length
    return StreamingResponse(gen(), media_type=resp.headers.get_content_type() or "video/mp4", headers=out_headers)


@app.get("/info")
def info(request: Request, url: str = Query(..., min_length=8, max_length=2000)):
    """Lee la información de un video publicado (YouTube/Facebook) sin descargarlo."""
    if _proxy_enabled():
        return _proxy_json(request, "/info")
    if not _current_user(request):
        return JSONResponse(status_code=401, content={"ok": False, "error": "Inicia sesión para usar Zeux Clip."})
    cached = _INFO_CACHE.get(url)
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    try:
        data = _extract_info(url)
        result = {
            "ok": True,
            "title": data.get("title"),
            "duration": data.get("duration"),
            "thumbnail": data.get("thumbnail"),
            "is_live": bool(data.get("is_live")),
            "webpage_url": data.get("webpage_url"),
        }
        _INFO_CACHE[url] = (time.time(), result)
        return result
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)[:300]})


@app.get("/fetch")
def fetch(request: Request, url: str = Query(..., min_length=8, max_length=2000)):
    """Descarga el video (máx. 720p, MP4) y lo entrega al navegador con CORS abierto."""
    if _proxy_enabled():
        return _proxy_stream(request, "/fetch")
    _u = _current_user(request)
    if not _u:
        return JSONResponse(status_code=401, content={"ok": False, "error": "Inicia sesión para usar Zeux Clip."})
    _is_live, _live_err = _live_gate(request, _u, url)
    if _live_err is not None:
        return _live_err
    if _is_live:
        _log_live_attempt(request, _u["id"])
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


# --- Descarga por trabajos (flujo web) ---------------------------------------
# La descarga larga no debe dejar una petición abierta minutos sin enviar
# datos (los navegadores y túneles la cortan). La página inicia un trabajo,
# consulta su progreso real cada 2 s y al final recoge el archivo, que ya
# baja al instante.
_JOBS = {}
_JOBS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloads")
os.makedirs(_JOBS_DIR, exist_ok=True)


def _run_download(job_id: str, url: str):
    job = _JOBS[job_id]
    outtmpl = os.path.join(_JOBS_DIR, job_id + ".%(ext)s")
    cmd = [
        "yt-dlp",
        "-f",
        "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best",
        "--merge-output-format",
        "mp4",
        "--no-playlist",
        "--newline",
        "--progress",
        "--progress-template",
        "download:%(progress._percent_str)s",
        "--retries",
        "10",
        "--extractor-retries",
        "5",
        "--fragment-retries",
        "10",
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
        cmd += ["--js-runtimes", "node"]
    cookies = _cookies_path()
    if cookies:
        cmd += ["--cookies", cookies]
    cmd[0:1] = [sys.executable, "-m", "yt_dlp"]
    cmd.append(url)
    _tail = []
    # YouTube falla de forma intermitente (red, clientes, muro anti-bots):
    # una sola intentona no basta. Se reintenta hasta 3 veces, limpiando los
    # parciales entre intentos; el crédito solo se pierde si todo falla.
    for attempt in range(3):
        if attempt:
            job["phase"] = "Reintentando la descarga…"
            job["pct"] = 0.0
            for _f in os.listdir(_JOBS_DIR):
                if _f.startswith(job_id + "."):
                    try:
                        os.remove(os.path.join(_JOBS_DIR, _f))
                    except OSError:
                        pass
            time.sleep(3)
        try:
            child_env = dict(os.environ)
            child_env["PYTHONUNBUFFERED"] = "1"
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=child_env)
            for line in proc.stdout:
                line = line.strip()
                if line:
                    _tail.append(line)
                    del _tail[:-20]
                m = None
                if line.startswith("download:"):
                    m = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
                elif re.fullmatch(r"\d+(?:\.\d+)?%", line):
                    m = re.match(r"(\d+(?:\.\d+)?)%", line)
                if m:
                    job["phase"] = "Descargando el video…"
                    val = float(m.group(1))
                    if val > job["pct"]:
                        job["pct"] = min(val, 96.0)
                elif "[Merger]" in line or "Merging" in line:
                    job["phase"] = "Preparando el archivo…"
                    job["pct"] = max(job["pct"], 97.0)
            proc.wait(timeout=1200)
            files = [f for f in os.listdir(_JOBS_DIR) if f.startswith(job_id + ".")]
            if proc.returncode == 0 and files:
                job["file"] = os.path.join(_JOBS_DIR, files[0])
                job["pct"] = 100.0
                job["status"] = "done"
                break
            job["status"] = "error"
            job["error"] = "No se pudo descargar el video."
        except Exception as exc:  # noqa: BLE001
            job["status"] = "error"
            job["error"] = str(exc)[:200]
        if job["status"] == "error" and attempt < 2:
            # La página abandona el trabajo si ve «error»: entre reintentos
            # el estado visible sigue siendo «descargando».
            job["status"] = "downloading"
            job["error"] = ""
    if job["status"] == "error":
        try:
            with open(os.path.join(_JOBS_DIR, "job-errors.log"), "a", encoding="utf-8") as fh:
                fh.write("\n=== %s job=%s url=%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), job_id, url))
                fh.write("\n".join(_tail) + "\n")
        except OSError:
            pass
    if job["status"] == "error" and job.get("consumed"):
        _refund_credit(job.get("user_id"))
        if job.get("live"):
            _refund_live(job.get("user_id"))


@app.post("/billing/subscription")
def billing_subscription(request: Request, payload: dict):
    """Registra el ID de suscripción de PayPal que el usuario acaba de crear."""
    if _proxy_enabled():
        return _proxy_json(request, "/billing/subscription", payload)
    user = _current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"ok": False})
    sid = str(payload.get("subscription_id", "")).strip()[:64]
    period = str(payload.get("period", "monthly"))
    if period not in ("monthly", "yearly"):
        period = "monthly"
    if not sid:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Falta el ID de suscripción."})
    conn = _db()
    try:
        conn.execute(
            "INSERT INTO payments(user_id, provider, period, amount, currency, txn, status, ts, by_admin) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (user["id"], "paypal", period, _PRO_PRICES[period], "USD", sid, "created", int(time.time()), None),
        )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@app.post("/usage/clip")
def usage_clip(request: Request, payload: dict):
    """Registra la generación de un clip desde un archivo subido (sin descarga)."""
    if _proxy_enabled():
        return _proxy_json(request, "/usage/clip", payload)
    user = _current_user(request)
    if not user:
        return JSONResponse(status_code=401, content={"ok": False, "error": "Inicia sesión para usar Zeux Clip."})
    ok_credit, plan_info, credit_err = _consume_credit(request, user, "upload")
    if not ok_credit:
        return JSONResponse(status_code=402, content={"ok": False, "error": credit_err, "plan": plan_info})
    return {"ok": True, "plan": plan_info}


@app.get("/billing/plans")
def billing_plans(request: Request):
    """Planes y enlaces de pago PayPal para el usuario actual."""
    if _proxy_enabled():
        return _proxy_json(request, "/billing/plans")
    user = _current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"ok": False})
    conn = _db()
    try:
        info = _plan_info(user, conn)
    finally:
        conn.close()
    return {
        "ok": True,
        "plan": info,
        "free": {"days": _FREE_DAYS, "clips": _FREE_CLIPS},
        "pro": {
            "monthly": {"price": _PRO_PRICES["monthly"], "url": _paypal_link(user["email"], "monthly")},
            "yearly": {"price": _PRO_PRICES["yearly"], "url": _paypal_link(user["email"], "yearly")},
        },
        "receiver": _PAYPAL_EMAIL,
    }


@app.post("/fetch-start")
def fetch_start(request: Request, payload: dict):
    if _proxy_enabled():
        return _proxy_json(request, "/fetch-start", payload)
    user = _current_user(request)
    if not user:
        return JSONResponse(status_code=401, content={"ok": False, "error": "Inicia sesión para usar Zeux Clip."})
    url = str(payload.get("url", "")).strip()
    if len(url) < 8 or len(url) > 2000:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Enlace no válido."})
    # Limpieza de trabajos viejos (más de 1 hora)
    now = time.time()
    for jid in [k for k, v in list(_JOBS.items()) if now - v["created"] > 3600]:
        old = _JOBS.pop(jid, None)
        if old and old.get("file") and os.path.exists(old["file"]):
            try:
                os.remove(old["file"])
            except OSError:
                pass
    is_live, live_err = _live_gate(request, user, url)
    if live_err is not None:
        return live_err
    ok_credit, plan_info, credit_err = _consume_credit(request, user, "fetch")
    if not ok_credit:
        return JSONResponse(status_code=402, content={"ok": False, "error": credit_err, "plan": plan_info})
    if is_live and not plan_info["unlimited"]:
        _log_live_attempt(request, user["id"])
    job_id = secrets.token_hex(8)
    _JOBS[job_id] = {"status": "downloading", "pct": 0.0, "phase": "Analizando el enlace…", "created": now, "file": None, "error": "", "user_id": user["id"], "consumed": True, "live": bool(is_live and not plan_info["unlimited"])}
    threading.Thread(target=_run_download, args=(job_id, url), daemon=True).start()
    return {"ok": True, "job": job_id}


@app.get("/fetch-status")
def fetch_status(request: Request, job: str = Query(..., min_length=4, max_length=64)):
    if _proxy_enabled():
        return _proxy_json(request, "/fetch-status")
    if not _current_user(request):
        return JSONResponse(status_code=401, content={"ok": False, "error": "Inicia sesión para usar Zeux Clip."})
    data = _JOBS.get(job)
    if data is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Trabajo no encontrado."})
    return {"ok": True, "status": data["status"], "pct": data["pct"], "phase": data["phase"], "error": data["error"]}


@app.get("/fetch-file")
def fetch_file(request: Request, job: str = Query(..., min_length=4, max_length=64)):
    if _proxy_enabled():
        return _proxy_stream(request, "/fetch-file")
    if not _current_user(request):
        return JSONResponse(status_code=401, content={"ok": False, "error": "Inicia sesión para usar Zeux Clip."})
    data = _JOBS.get(job)
    if data is None or data["status"] != "done" or not data.get("file"):
        return JSONResponse(status_code=409, content={"ok": False, "error": "El archivo todavía no está listo."})
    return FileResponse(
        data["file"],
        media_type="video/mp4",
        filename="zeux-video.mp4",
        headers={"Access-Control-Allow-Origin": "*"},
    )


# --- Transcripción automática (subtítulos reales con Whisper) -----------------
_WHISPER = {"model": None}
_TRANSCRIBE_CACHE = {}


def _whisper_model():
    if _WHISPER["model"] is None:
        import sys

        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ts-spaces", "generador-de-clips", "server")
        sys.path.insert(0, os.path.join(base, "vendor-whisper"))
        from faster_whisper import WhisperModel

        _WHISPER["model"] = WhisperModel(
            os.path.join(base, "models", "faster-whisper-base"),
            device="cpu",
            compute_type="int8",
            cpu_threads=2,
        )
    return _WHISPER["model"]


@app.post("/transcribe")
def transcribe(request: Request, payload: dict):
    if _proxy_enabled():
        return _proxy_json(request, "/transcribe", payload)
    if not _current_user(request):
        return JSONResponse(status_code=401, content={"ok": False, "error": "Inicia sesión para usar Zeux Clip."})
    job_id = str(payload.get("job", ""))
    data = _JOBS.get(job_id)
    if data is None or data["status"] != "done" or not data.get("file"):
        return JSONResponse(status_code=409, content={"ok": False, "error": "Primero termina de cargar el video."})
    try:
        start = max(0.0, float(payload.get("start", 0)))
        end = float(payload.get("end", 0))
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Tramo no válido."})
    dur = end - start
    if dur <= 0 or dur > 300:
        return JSONResponse(status_code=400, content={"ok": False, "error": "El tramo debe durar entre 1 segundo y 5 minutos para transcribirlo."})
    key = (job_id, round(start), round(end))
    if key in _TRANSCRIBE_CACHE:
        return _TRANSCRIBE_CACHE[key]
    wav = os.path.join(_JOBS_DIR, job_id + "-audio.wav")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", str(start), "-t", str(dur), "-i", data["file"], "-vn", "-ac", "1", "-ar", "16000", wav],
            capture_output=True, timeout=120, check=True,
        )
        segments, _info = _whisper_model().transcribe(wav, language="es", beam_size=1, vad_filter=True)
        raw = []
        for seg in segments:
            text = (seg.text or "").strip()
            if text:
                raw.append((float(seg.start), float(seg.end), text))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"ok": False, "error": "No se pudo transcribir el audio: " + str(exc)[:160]})
    finally:
        if os.path.exists(wav):
            try:
                os.remove(wav)
            except OSError:
                pass
    # Repartir en líneas cortas (≤42 caracteres) con tiempos proporcionales
    cues = []
    for s0, s1, text in raw:
        words = text.split()
        chunks, cur = [], ""
        for w in words:
            if len(cur) + len(w) + 1 > 42 and cur:
                chunks.append(cur)
                cur = w
            else:
                cur = (cur + " " + w).strip()
        if cur:
            chunks.append(cur)
        total = sum(max(4, len(c)) for c in chunks) or 1
        acc = s0
        for c in chunks:
            nxt = acc + (max(4, len(c)) / total) * (s1 - s0)
            cues.append({"from": round(acc, 2), "to": round(nxt, 2), "text": c})
            acc = nxt
    # Sin huecos: cada subtítulo llega hasta el inicio del siguiente
    for i in range(len(cues) - 1):
        cues[i]["to"] = cues[i + 1]["from"]
    if cues:
        cues[-1]["to"] = round(dur, 2)
        cues[0]["from"] = 0.0
    result = {"ok": True, "cues": cues, "text": "\n".join(c["text"] for c in cues)}
    _TRANSCRIBE_CACHE[key] = result
    return result


# --- Cuentas de usuario (paso 1 de la versión de pago) -----------------------
# Registro con aprobación del administrador. La primera cuenta registrada con
# el correo del dueño se convierte en admin (owner) automáticamente; el resto
# nace «pending» y no puede entrar hasta que el admin la apruebe.
_ADMIN_EMAIL = "omarlaydeker@gmail.com"
_DB_PATH = os.environ.get(
    "ZEUX_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.db")
)


def _db():
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            pass_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            plan TEXT NOT NULL DEFAULT 'free',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sessions(
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            expires INTEGER NOT NULL)"""
    )
    try:
        conn.execute("ALTER TABLE users ADD COLUMN terms_accepted_at INTEGER")
    except sqlite3.OperationalError:
        pass  # la columna ya existe
    for col, decl in (
        ("email_canon", "TEXT"),
        ("reg_ip", "TEXT"),
        ("fingerprint", "TEXT"),
        ("trial_start", "INTEGER"),
        ("pro_until", "INTEGER"),
        ("clips_used", "INTEGER NOT NULL DEFAULT 0"),
    ):
        try:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError:
            pass  # la columna ya existe
    conn.execute(
        """CREATE TABLE IF NOT EXISTS usage_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            ts INTEGER NOT NULL,
            ip TEXT,
            fingerprint TEXT)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            provider TEXT NOT NULL,
            period TEXT NOT NULL,
            amount REAL NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            txn TEXT,
            status TEXT NOT NULL DEFAULT 'confirmed',
            ts INTEGER NOT NULL,
            by_admin INTEGER)"""
    )
    conn.commit()
    return conn


# --- Planes, cuotas, anti-duplicados y pagos (Paso 2) -------------------------
_PAYPAL_EMAIL = "omarlaydekel@outlook.com"
_FREE_DAYS = 7
_FREE_CLIPS = 10
_PRO_PRICES = {"monthly": 9.99, "yearly": 100.0}
_PRO_DAYS = {"monthly": 30, "yearly": 365}
_DISPOSABLE = {
    "mailinator.com", "guerrillamail.com", "guerrillamailblock.com",
    "10minutemail.com", "tempmail.com", "temp-mail.org", "throwawaymail.com",
    "yopmail.com", "getnada.com", "trashmail.com", "fakeinbox.com",
    "sharklasers.com", "dispostable.com", "maildrop.cc", "mohmal.com",
    "emailondeck.com", "spamgourmet.com", "mytemp.email", "burnermail.io",
    "pokemail.net", "spam4.me", "bccto.me", "mintemail.com", "mailcatch.com",
    "tempinbox.com", "discard.email", "mailnesia.com", "mt2009.com",
    "thankyou2010.com", "trash2009.com", "guerrillamail.info",
}


def _canon_email(email: str) -> str:
    """Correo canónico anti-duplicados: minúsculas, sin etiquetas +xxx y,
    en Gmail, sin puntos en la parte local (omar.pena+1@gmail = omarpena@gmail)."""
    email = (email or "").strip().lower()
    if "@" not in email:
        return email
    local, domain = email.rsplit("@", 1)
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "")[:64]


def _plan_info(row, conn=None) -> dict:
    """Estado efectivo del plan de un usuario (free con prueba, pro, owner)."""
    now = int(time.time())
    role = row["role"]
    plan = row["plan"]
    if role == "admin" or plan == "owner":
        return {"effective": "owner", "unlimited": True, "clips_used": row["clips_used"] or 0,
                "clips_limit": None, "clips_left": None, "trial_days_left": None,
                "trial_end": None, "pro_until": None, "can_generate": True,
                "live_limit": None, "live_used_today": 0}
    pro_until = row["pro_until"]
    if plan == "pro" and (pro_until is None or pro_until > now):
        return {"effective": "pro", "unlimited": True, "clips_used": row["clips_used"] or 0,
                "clips_limit": None, "clips_left": None, "trial_days_left": None,
                "trial_end": None, "pro_until": pro_until, "can_generate": True,
                "live_limit": None, "live_used_today": 0}
    # Plan gratuito: la prueba corre desde la aprobación de la cuenta.
    trial_start = row["trial_start"]
    if trial_start is None and row["status"] == "active" and conn is not None:
        trial_start = now
        conn.execute("UPDATE users SET trial_start = ? WHERE id = ?", (now, row["id"]))
        conn.commit()
    used = row["clips_used"] or 0
    if trial_start is None:
        return {"effective": "free", "unlimited": False, "clips_used": used,
                "clips_limit": _FREE_CLIPS, "clips_left": _FREE_CLIPS,
                "trial_days_left": _FREE_DAYS, "trial_end": None,
                "pro_until": pro_until, "can_generate": row["status"] == "active",
                "live_limit": _LIVE_FREE_DAILY,
                "live_used_today": _live_used_today(conn, row["id"]) if conn is not None else 0}
    trial_end = trial_start + _FREE_DAYS * 86400
    days_left = max(0, (trial_end - now + 86399) // 86400)
    clips_left = max(0, _FREE_CLIPS - used)
    expired = now >= trial_end
    return {"effective": "free", "unlimited": False, "clips_used": used,
            "clips_limit": _FREE_CLIPS, "clips_left": clips_left,
            "trial_days_left": days_left, "trial_end": trial_end,
            "pro_until": pro_until,
            "can_generate": (not expired) and clips_left > 0,
            "live_limit": _LIVE_FREE_DAILY,
            "live_used_today": _live_used_today(conn, row["id"]) if conn is not None else 0}


def _log_event(conn, user_id, kind, ip="", fingerprint=""):
    conn.execute(
        "INSERT INTO usage_events(user_id, kind, ts, ip, fingerprint) VALUES(?,?,?,?,?)",
        (user_id, kind, int(time.time()), ip or None, (fingerprint or "")[:128] or None),
    )


def _consume_credit(request: Request, user, kind: str):
    """Consume 1 clip del plan si procede. Devuelve (ok, info, error)."""
    conn = _db()
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        info = _plan_info(row, conn)
        ip = _client_ip(request)
        fp = str(request.headers.get("x-fingerprint", ""))[:128]
        if info["unlimited"]:
            _log_event(conn, user["id"], kind, ip, fp)
            conn.commit()
            return True, info, ""
        if not info["can_generate"]:
            if info["trial_end"] and int(time.time()) >= info["trial_end"]:
                err = "Tu prueba gratuita de 7 días terminó. Pásate a Pro para seguir creando clips sin límites."
            else:
                err = "Ya usaste tus 10 clips gratuitos. Pásate a Pro para seguir creando clips sin límites."
            return False, info, err
        conn.execute("UPDATE users SET clips_used = clips_used + 1 WHERE id = ?", (user["id"],))
        _log_event(conn, user["id"], kind, ip, fp)
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        return True, _plan_info(row, conn), ""
    finally:
        conn.close()


_LIVE_FREE_DAILY = 1


def _ast_day_start(ts=None):
    """Inicio del día de hoy en hora de República Dominicana (UTC-4)."""
    import datetime as _dt

    tz = _dt.timezone(_dt.timedelta(hours=-4))
    now = _dt.datetime.fromtimestamp(ts if ts is not None else time.time(), tz)
    return int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def _live_used_today(conn, user_id):
    start = _ast_day_start()
    live = conn.execute(
        "SELECT COUNT(*) AS n FROM usage_events WHERE user_id = ? AND kind = 'live' AND ts >= ?",
        (user_id, start),
    ).fetchone()["n"]
    refunds = conn.execute(
        "SELECT COUNT(*) AS n FROM usage_events WHERE user_id = ? AND kind = 'live_refund' AND ts >= ?",
        (user_id, start),
    ).fetchone()["n"]
    return max(0, live - refunds)


def _url_is_live(url):
    """¿La URL es una transmisión en vivo? Usa la caché de /info si existe."""
    cached = _INFO_CACHE.get(url)
    if cached and time.time() - cached[0] < 600:
        return bool(cached[1].get("is_live"))
    try:
        data = _extract_info(url)
        result = {
            "ok": True,
            "title": data.get("title"),
            "duration": data.get("duration"),
            "thumbnail": data.get("thumbnail"),
            "is_live": bool(data.get("is_live")),
            "webpage_url": data.get("webpage_url"),
        }
        _INFO_CACHE[url] = (time.time(), result)
        return bool(data.get("is_live"))
    except Exception:  # noqa: BLE001
        return False


def _live_gate(request, user, url):
    """Puerta del en vivo: (es_en_vivo, respuesta_error_o_None)."""
    if not _url_is_live(url):
        return False, None
    conn = _db()
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        info = _plan_info(row, conn)
        if info["unlimited"]:
            return True, None
        if _live_used_today(conn, user["id"]) >= _LIVE_FREE_DAILY:
            return True, JSONResponse(
                status_code=402,
                content={
                    "ok": False,
                    "error": "El plan Free permite crear clips de transmisiones en vivo 1 vez al día. Ya usaste tu intento de hoy: pásate a Pro para en vivo ilimitado.",
                    "plan": info,
                },
            )
        return True, None
    finally:
        conn.close()


def _log_live_attempt(request, user_id):
    conn = _db()
    try:
        _log_event(conn, user_id, "live", _client_ip(request), str(request.headers.get("x-fingerprint", ""))[:128])
        conn.commit()
    finally:
        conn.close()


def _refund_live(user_id):
    if not user_id:
        return
    conn = _db()
    try:
        _log_event(conn, user_id, "live_refund")
        conn.commit()
    finally:
        conn.close()


def _refund_credit(user_id):
    if not user_id:
        return
    conn = _db()
    try:
        conn.execute(
            "UPDATE users SET clips_used = MAX(0, clips_used - 1) WHERE id = ?", (user_id,)
        )
        _log_event(conn, user_id, "refund")
        conn.commit()
    finally:
        conn.close()


def _dup_flags(conn, row) -> list:
    """Señales de posible cuenta duplicada para el panel del administrador."""
    flags = []
    if row["reg_ip"]:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE reg_ip = ? AND id != ?",
            (row["reg_ip"], row["id"]),
        ).fetchone()["c"]
        if n:
            flags.append(f"Misma IP que {n} cuenta(s) más")
    if row["fingerprint"]:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE fingerprint = ? AND id != ?",
            (row["fingerprint"], row["id"]),
        ).fetchone()["c"]
        if n:
            flags.append(f"Mismo dispositivo que {n} cuenta(s) más")
    return flags


def _paypal_link(user_email: str, period: str) -> str:
    from urllib.parse import urlencode
    amount = _PRO_PRICES[period]
    item = "Zeux Clip Pro - Mensual" if period == "monthly" else "Zeux Clip Pro - Anual"
    params = {
        "cmd": "_xclick-subscriptions",
        "business": _PAYPAL_EMAIL,
        "item_name": item,
        "a3": f"{amount:.2f}",
        "p3": 1,
        "t3": "M" if period == "monthly" else "Y",
        "src": 1,
        "currency_code": "USD",
        "custom": user_email,
        "no_shipping": 1,
    }
    return "https://www.paypal.com/cgi-bin/webscr?" + urlencode(params)



def _hash_pw(password: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt_hex), 200_000
    ).hex()


def _public_user(row, conn=None, admin=False) -> dict:
    data = {
        "id": row["id"],
        "email": row["email"],
        "name": row["name"],
        "role": row["role"],
        "plan": row["plan"],
        "status": row["status"],
        "created_at": row["created_at"],
        "plan_info": _plan_info(row, conn),
    }
    if conn is not None and row["role"] == "admin":
        data["pending_count"] = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE status = 'pending'"
        ).fetchone()["c"]
    if admin and conn is not None:
        pay = conn.execute(
            "SELECT txn, status, period, ts FROM payments WHERE user_id = ? ORDER BY ts DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        if pay:
            data["subscription"] = {"id": pay["txn"], "status": pay["status"], "period": pay["period"], "ts": pay["ts"]}
    if admin:
        data["reg_ip"] = row["reg_ip"]
        data["fingerprint"] = (row["fingerprint"] or "")[:12]
        data["flags"] = _dup_flags(conn, row) if conn is not None else []
    return data


def _current_user(request: Request):
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    token = auth[7:].strip()
    if not token:
        return None
    conn = _db()
    try:
        row = conn.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token = ? AND s.expires > ?",
            (token, int(time.time())),
        ).fetchone()
        if row is None or row["status"] != "active":
            return None
        return row
    finally:
        conn.close()


def _require_admin(request: Request):
    user = _current_user(request)
    if user is None or user["role"] != "admin":
        return None
    return user


@app.post("/auth/register")
def auth_register(request: Request, payload: dict):
    if _proxy_enabled():
        return _proxy_json(request, "/auth/register", payload)
    if payload.get("terms") is not True:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Debes aceptar los Términos de Uso y Condiciones para crear tu cuenta."})
    name = str(payload.get("name", "")).strip()[:80]
    email = str(payload.get("email", "")).strip().lower()[:120]
    password = str(payload.get("password", ""))
    if not name:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Escribe tu nombre."})
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Ese correo no es válido."})
    if len(password) < 8:
        return JSONResponse(status_code=400, content={"ok": False, "error": "La contraseña debe tener al menos 8 caracteres."})
    domain = email.rsplit("@", 1)[-1]
    if domain in _DISPOSABLE:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Ese tipo de correo temporal no está permitido. Usa un correo permanente."})
    canon = _canon_email(email)
    ip = _client_ip(request)
    fp = str(payload.get("fp", ""))[:128]
    conn = _db()
    try:
        recientes = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE reg_ip = ? AND created_at > ?",
            (ip, int(time.time()) - 86400),
        ).fetchone()["c"]
        if recientes >= 5:
            return JSONResponse(status_code=429, content={"ok": False, "error": "Demasiados registros desde esta conexión hoy. Inténtalo mañana o habla con el administrador."})
        if conn.execute("SELECT 1 FROM users WHERE email = ? OR email_canon = ?", (email, canon)).fetchone():
            return JSONResponse(status_code=409, content={"ok": False, "error": "Ya existe una cuenta con ese correo (o una variante suya). Cada persona puede tener una sola cuenta."})
        is_owner = email == _ADMIN_EMAIL and not conn.execute(
            "SELECT 1 FROM users WHERE role = 'admin'"
        ).fetchone()
        salt = secrets.token_hex(16)
        conn.execute(
            "INSERT INTO users(email, name, pass_hash, salt, role, plan, status, created_at, terms_accepted_at, email_canon, reg_ip, fingerprint) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                email,
                name,
                _hash_pw(password, salt),
                salt,
                "admin" if is_owner else "user",
                "owner" if is_owner else "free",
                "active" if is_owner else "pending",
                int(time.time()),
                int(time.time()),
                canon,
                ip or None,
                fp or None,
            ),
        )
        conn.commit()
        return {
            "ok": True,
            "status": "active" if is_owner else "pending",
            "message": (
                "Cuenta de administrador creada. Ya puedes entrar."
                if is_owner
                else "Cuenta creada. Queda pendiente de aprobación del administrador."
            ),
        }
    finally:
        conn.close()


@app.post("/auth/login")
def auth_login(request: Request, payload: dict):
    if _proxy_enabled():
        return _proxy_json(request, "/auth/login", payload)
    email = str(payload.get("email", "")).strip().lower()[:120]
    password = str(payload.get("password", ""))
    conn = _db()
    try:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if row is None or not secrets.compare_digest(
            _hash_pw(password, row["salt"]), row["pass_hash"]
        ):
            return JSONResponse(status_code=401, content={"ok": False, "error": "Correo o contraseña incorrectos."})
        if row["status"] == "pending":
            return JSONResponse(status_code=403, content={"ok": False, "error": "Tu cuenta está pendiente de aprobación del administrador."})
        if row["status"] == "suspended":
            return JSONResponse(status_code=403, content={"ok": False, "error": "Tu cuenta está suspendida. Habla con el administrador."})
        token = secrets.token_hex(32)
        conn.execute(
            "INSERT INTO sessions(token, user_id, expires) VALUES(?,?,?)",
            (token, row["id"], int(time.time()) + 30 * 24 * 3600),
        )
        fp = str(payload.get("fp", ""))[:128]
        if fp:
            conn.execute("UPDATE users SET fingerprint = ? WHERE id = ?", (fp, row["id"]))
        _log_event(conn, row["id"], "login", _client_ip(request), fp)
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
        return {"ok": True, "token": token, "user": _public_user(row, conn)}
    finally:
        conn.close()


@app.get("/auth/me")
def auth_me(request: Request):
    if _proxy_enabled():
        return _proxy_json(request, "/auth/me")
    user = _current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"ok": False})
    conn = _db()
    try:
        return {"ok": True, "user": _public_user(user, conn)}
    finally:
        conn.close()


@app.post("/auth/logout")
def auth_logout(request: Request):
    if _proxy_enabled():
        return _proxy_json(request, "/auth/logout", {})
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        conn = _db()
        try:
            conn.execute("DELETE FROM sessions WHERE token = ?", (auth[7:].strip(),))
            conn.commit()
        finally:
            conn.close()
    return {"ok": True}


@app.get("/admin/users")
def admin_users(request: Request):
    if _proxy_enabled():
        return _proxy_json(request, "/admin/users")
    if _require_admin(request) is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "Solo el administrador."})
    conn = _db()
    try:
        rows = conn.execute("SELECT * FROM users ORDER BY created_at").fetchall()
        return {"ok": True, "users": [_public_user(r, conn, admin=True) for r in rows]}
    finally:
        conn.close()


@app.post("/admin/users/{user_id}/action")
def admin_user_action(request: Request, user_id: int, payload: dict):
    if _proxy_enabled():
        return _proxy_json(request, f"/admin/users/{user_id}/action", payload)
    admin = _require_admin(request)
    if admin is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "Solo el administrador."})
    action = str(payload.get("action", ""))
    conn = _db()
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            return JSONResponse(status_code=404, content={"ok": False, "error": "Usuario no encontrado."})
        if action == "delete":
            if row["id"] == admin["id"]:
                return JSONResponse(status_code=400, content={"ok": False, "error": "No puedes eliminar tu propia cuenta."})
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        elif action == "approve":
            conn.execute(
                "UPDATE users SET status = 'active', trial_start = COALESCE(trial_start, ?) WHERE id = ?",
                (int(time.time()), user_id),
            )
        elif action == "activate_pro":
            period = str(payload.get("period", "monthly"))
            if period not in ("monthly", "yearly"):
                return JSONResponse(status_code=400, content={"ok": False, "error": "Periodo no válido."})
            now = int(time.time())
            base = row["pro_until"] if row["pro_until"] and row["pro_until"] > now else now
            conn.execute(
                "UPDATE users SET plan = 'pro', pro_until = ? WHERE id = ?",
                (base + _PRO_DAYS[period] * 86400, user_id),
            )
            conn.execute(
                "INSERT INTO payments(user_id, provider, period, amount, currency, txn, status, ts, by_admin) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (user_id, "paypal", period, _PRO_PRICES[period], "USD",
                 str(payload.get("txn", ""))[:80] or None, "confirmed", now, admin["id"]),
            )
        elif action == "revoke_pro":
            conn.execute("UPDATE users SET plan = 'free', pro_until = NULL WHERE id = ?", (user_id,))
        elif action == "suspend":
            if row["id"] == admin["id"]:
                return JSONResponse(status_code=400, content={"ok": False, "error": "No puedes suspender tu propia cuenta."})
            conn.execute("UPDATE users SET status = 'suspended' WHERE id = ?", (user_id,))
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        elif action == "plan":
            plan = str(payload.get("plan", ""))
            if plan not in ("free", "pro", "owner"):
                return JSONResponse(status_code=400, content={"ok": False, "error": "Plan no válido."})
            conn.execute("UPDATE users SET plan = ? WHERE id = ?", (plan, user_id))
        else:
            return JSONResponse(status_code=400, content={"ok": False, "error": "Acción no válida."})
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return {"ok": True, "user": _public_user(row, conn, admin=True) if row else None}
    finally:
        conn.close()


@app.post("/admin/users")
def admin_create_user(request: Request, payload: dict):
    """El admin crea una cuenta directamente (nace activa; sirve para demos)."""
    if _proxy_enabled():
        return _proxy_json(request, "/admin/users", payload)
    if _require_admin(request) is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "Solo el administrador."})
    name = str(payload.get("name", "")).strip()[:80]
    email = str(payload.get("email", "")).strip().lower()[:120]
    password = str(payload.get("password", ""))
    plan = str(payload.get("plan", "free"))
    if plan not in ("free", "pro"):
        plan = "free"
    if not name or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Nombre o correo no válidos."})
    if len(password) < 8:
        return JSONResponse(status_code=400, content={"ok": False, "error": "La contraseña debe tener al menos 8 caracteres."})
    conn = _db()
    try:
        canon = _canon_email(email)
        if conn.execute("SELECT 1 FROM users WHERE email = ? OR email_canon = ?", (email, canon)).fetchone():
            return JSONResponse(status_code=409, content={"ok": False, "error": "Ya existe una cuenta con ese correo."})
        salt = secrets.token_hex(16)
        cur = conn.execute(
            "INSERT INTO users(email, name, pass_hash, salt, role, plan, status, created_at, email_canon, trial_start) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (email, name, _hash_pw(password, salt), salt, "user", plan, "active",
             int(time.time()), canon, int(time.time())),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        return {"ok": True, "user": _public_user(row, conn, admin=True)}
    finally:
        conn.close()
