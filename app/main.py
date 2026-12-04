"""audioTXT — transcrição de áudio local com Whisper (GPU) e painel web.

FastAPI serve o front-end, protege tudo com senha (definida no Coolify),
expõe métricas de CPU/GPU, gerencia o download dos modelos e transcreve o
áudio enviado, transmitindo cada trecho ao vivo via SSE.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
import time
import uuid
import zipfile
from io import BytesIO
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import metrics, summarizer, transcriber

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(BASE_DIR, "web")
DATA_DIR = os.environ.get("AUDIOTXT_DATA_DIR", "/data")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
RESULT_DIR = os.path.join(DATA_DIR, "results")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(RESULT_DIR, exist_ok=True)

PASSWORD = os.environ.get("AUDIOTXT_PASSWORD", "")
SECRET = os.environ.get("AUDIOTXT_SESSION_SECRET") or secrets.token_hex(32)
COOKIE = "audiotxt_session"
MAX_AGE = int(os.environ.get("AUDIOTXT_SESSION_HOURS", "72")) * 3600

serializer = URLSafeTimedSerializer(SECRET, salt="audiotxt")
app = FastAPI(title="audioTXT", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    """Evita que o CDN/navegador sirvam JS/CSS antigos após um deploy.

    Com no-cache o cliente/CDN revalidam pelo ETag e pegam a versão nova assim
    que ela muda (os assets também são versionados com ?v= no HTML).
    """
    resp = await call_next(request)
    if request.url.path.startswith("/static"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp

# metadados de transcrições em memória (job_id -> info)
JOBS: dict[str, dict] = {}
SUMMARY_JOBS: dict[str, dict] = {}


# --------------------------------------------------------------------------
# Autenticação por cookie assinado
# --------------------------------------------------------------------------
def is_authed(request: Request) -> bool:
    if not PASSWORD:
        # sem senha configurada: libera (mostra aviso no front)
        return True
    token = request.cookies.get(COOKIE)
    if not token:
        return False
    try:
        serializer.loads(token, max_age=MAX_AGE)
        return True
    except (BadSignature, Exception):
        return False


def require_auth(request: Request):
    if not is_authed(request):
        raise HTTPException(status_code=401, detail="Não autorizado")
    return True


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if is_authed(request):
        return RedirectResponse("/", status_code=302)
    return FileResponse(os.path.join(WEB_DIR, "login.html"))


@app.post("/api/login")
def login(request: Request, password: str = Form("")):
    if not PASSWORD:
        return JSONResponse({"ok": True, "no_password": True})
    if secrets.compare_digest(password, PASSWORD):
        token = serializer.dumps("ok")
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            COOKIE, token, max_age=MAX_AGE, httponly=True, samesite="lax",
            secure=os.environ.get("AUDIOTXT_COOKIE_SECURE", "true") == "true",
        )
        return resp
    return JSONResponse({"ok": False, "error": "Senha incorreta"}, status_code=401)


@app.post("/api/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE)
    return resp


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not is_authed(request):
        return RedirectResponse("/login", status_code=302)
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


# --------------------------------------------------------------------------
# Config, métricas e modelos
# --------------------------------------------------------------------------
@app.get("/api/config")
def config(_: bool = Depends(require_auth)):
    return {
        "gpu_available": metrics.gpu_available(),
        "active_device": transcriber.active_device(),
        "default_model": transcriber.DEFAULT_MODEL,
        "no_password": not PASSWORD,
    }


@app.get("/api/metrics")
def get_metrics(_: bool = Depends(require_auth)):
    return metrics.read_metrics()


@app.get("/api/models")
def list_models(_: bool = Depends(require_auth)):
    return {"models": transcriber.catalog(),
            "default": transcriber.DEFAULT_MODEL}


_downloads: dict[str, transcriber.DownloadJob] = {}


@app.get("/api/models/{model_id}/download")
def download_model(model_id: str, _: bool = Depends(require_auth)):
    if model_id not in transcriber.MODELS_BY_ID:
        raise HTTPException(404, "Modelo desconhecido")

    def stream():
        job = transcriber.DownloadJob(model_id)
        _downloads[model_id] = job
        total = transcriber.MODELS_BY_ID[model_id]["size_mb"]
        if transcriber.is_downloaded(model_id):
            yield sse("done", {"model": model_id, "already": True})
            return
        job.start()
        yield sse("start", {"model": model_id, "total_mb": total})
        while True:
            job.poll()
            if job.done:
                break
            mb = job.progress_mb()
            yield sse("progress", {
                "mb": mb, "total_mb": total,
                "percent": round(min(mb / total * 100, 99.5), 1) if total else 0,
            })
            time.sleep(0.8)
        _downloads.pop(model_id, None)
        if job.cancelled:
            yield sse("cancelled", {"model": model_id})
        elif job.error:
            yield sse("error", {"message": job.error})
        else:
            yield sse("done", {"model": model_id,
                               "mb": job.progress_mb(), "total_mb": total})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers=_sse_headers())


@app.post("/api/models/{model_id}/cancel")
def cancel_download(model_id: str, _: bool = Depends(require_auth)):
    if model_id not in transcriber.MODELS_BY_ID:
        raise HTTPException(404, "Modelo desconhecido")
    job = _downloads.get(model_id)
    if job:
        job.cancel()  # mata o subprocesso e apaga o parcial
        _downloads.pop(model_id, None)
        return {"ok": True, "cancelled": True}
    # sem download ativo: ainda assim remove resíduo parcial, se houver
    transcriber.delete_model(model_id)
    return {"ok": True, "cancelled": False}


@app.delete("/api/models/{model_id}")
def delete_model_route(model_id: str, _: bool = Depends(require_auth)):
    if model_id not in transcriber.MODELS_BY_ID:
        raise HTTPException(404, "Modelo desconhecido")
    job = _downloads.get(model_id)
    if job:
        job.cancel()
        _downloads.pop(model_id, None)
    removed = transcriber.delete_model(model_id)
    return {"ok": True, "removed": removed}


# --------------------------------------------------------------------------
# Modelos de resumo (LLM) — baixar/cancelar/apagar, no mesmo padrão do Whisper
# --------------------------------------------------------------------------
_summary_downloads: dict[str, summarizer.SummaryDownloadJob] = {}


@app.get("/api/summary/models")
def list_summary_models(_: bool = Depends(require_auth)):
    return {"models": summarizer.catalog(), "default": summarizer.DEFAULT_MODEL}


@app.get("/api/summary/models/{model_id}/download")
def download_summary_model(model_id: str, _: bool = Depends(require_auth)):
    if model_id not in summarizer.SUMMARY_BY_ID:
        raise HTTPException(404, "Modelo desconhecido")

    def stream():
        job = summarizer.SummaryDownloadJob(model_id)
        _summary_downloads[model_id] = job
        total = summarizer.SUMMARY_BY_ID[model_id]["size_mb"]
        if summarizer.is_downloaded(model_id):
            yield sse("done", {"model": model_id, "already": True})
            return
        job.start()
        yield sse("start", {"model": model_id, "total_mb": total})
        while True:
            job.poll()
            if job.done:
                break
            mb = job.progress_mb()
            yield sse("progress", {
                "mb": mb, "total_mb": total,
                "percent": round(min(mb / total * 100, 99.5), 1) if total else 0,
            })
            time.sleep(0.8)
        _summary_downloads.pop(model_id, None)
        if job.cancelled:
            yield sse("cancelled", {"model": model_id})
        elif job.error:
            yield sse("error", {"message": job.error})
        else:
            yield sse("done", {"model": model_id,
                               "mb": job.progress_mb(), "total_mb": total})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers=_sse_headers())


@app.post("/api/summary/models/{model_id}/cancel")
def cancel_summary_download(model_id: str, _: bool = Depends(require_auth)):
    if model_id not in summarizer.SUMMARY_BY_ID:
        raise HTTPException(404, "Modelo desconhecido")
    job = _summary_downloads.get(model_id)
    if job:
        job.cancel()
        _summary_downloads.pop(model_id, None)
        return {"ok": True, "cancelled": True}
    summarizer.delete_model(model_id)
    return {"ok": True, "cancelled": False}


@app.delete("/api/summary/models/{model_id}")
def delete_summary_model(model_id: str, _: bool = Depends(require_auth)):
    if model_id not in summarizer.SUMMARY_BY_ID:
        raise HTTPException(404, "Modelo desconhecido")
    job = _summary_downloads.get(model_id)
    if job:
        job.cancel()
        _summary_downloads.pop(model_id, None)
    removed = summarizer.delete_model(model_id)
    return {"ok": True, "removed": removed}


# --------------------------------------------------------------------------
# Upload + transcrição em segundo plano (sobrevive a reload; reconectável)
# --------------------------------------------------------------------------
_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _check_id(job_id: str):
    if not _ID_RE.match(job_id):
        raise HTTPException(400, "id inválido")


def _meta_path(job_id: str) -> str:
    return os.path.join(RESULT_DIR, f"{job_id}.json")


def _load_meta(job_id: str) -> dict | None:
    p = _meta_path(job_id)
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return None
    return None


@app.post("/api/upload")
async def upload(request: Request, file: UploadFile,
                 _: bool = Depends(require_auth)):
    job_id = uuid.uuid4().hex
    safe_name = os.path.basename(file.filename or "audio")
    dest = os.path.join(UPLOAD_DIR, f"{job_id}__{safe_name}")
    size = 0
    with open(dest, "wb") as fh:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            fh.write(chunk)
    JOBS[job_id] = _new_job(job_id, dest, safe_name, size)
    return {"job_id": job_id, "name": safe_name, "size": size}


def _new_job(job_id: str, path: str, name: str, size: int, status="uploaded") -> dict:
    return {
        "path": path, "name": name, "size": size, "created": time.time(),
        "status": status, "model": None, "language": None, "task": None,
        "segments": [], "logs": [], "duration": None, "detected_lang": None,
        "lang_prob": None, "device": None, "compute_type": None,
        "progress": 0.0, "elapsed": 0.0, "eta": 0.0, "speed": None,
        "text": None, "base": None, "error": None,
    }


# Upload em pedaços (chunks) — necessário p/ arquivos grandes atrás do Cloudflare,
# que limita o tamanho de cada requisição. O cliente envia em sequência.
@app.post("/api/upload/init")
async def upload_init(request: Request, _: bool = Depends(require_auth)):
    data = await request.json()
    job_id = uuid.uuid4().hex
    safe_name = os.path.basename(str(data.get("name") or "audio"))
    dest = os.path.join(UPLOAD_DIR, f"{job_id}__{safe_name}")
    open(dest, "wb").close()  # começa vazio
    JOBS[job_id] = _new_job(job_id, dest, safe_name, 0, status="uploading")
    return {"job_id": job_id}


@app.put("/api/upload/{job_id}/chunk")
async def upload_chunk(job_id: str, request: Request, _: bool = Depends(require_auth)):
    job = JOBS.get(job_id)
    if not job or job["status"] != "uploading":
        raise HTTPException(404, "Upload não encontrado")
    body = await request.body()
    with open(job["path"], "ab") as fh:
        fh.write(body)
    return {"ok": True, "received": os.path.getsize(job["path"])}


@app.post("/api/upload/{job_id}/finish")
async def upload_finish(job_id: str, _: bool = Depends(require_auth)):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Upload não encontrado")
    job["size"] = os.path.getsize(job["path"])
    job["status"] = "uploaded"
    return {"job_id": job_id, "name": job["name"], "size": job["size"]}


@app.post("/api/url/submit")
async def url_submit(request: Request, _: bool = Depends(require_auth)):
    """Recebe um link (YouTube/vídeo), baixa o áudio no servidor e transcreve.

    Não passa pelo upload do navegador, então ignora o limite do Cloudflare.
    """
    data = await request.json()
    url = str(data.get("url") or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise HTTPException(400, "Link inválido — use um endereço http/https.")
    model = str(data.get("model") or "")
    language = str(data.get("language") or "auto")
    task = str(data.get("task") or "transcribe")
    model_id = (model if model in transcriber.MODELS_BY_ID
                else transcriber.DEFAULT_MODEL)
    job_id = uuid.uuid4().hex
    JOBS[job_id] = _new_job(job_id, "", "link", 0, status="fetching")
    JOBS[job_id].update(model=model_id, language=language, task=task,
                        source_url=url)
    threading.Thread(target=_run_url_job,
                     args=(job_id, url, model_id, language, task),
                     daemon=True).start()
    return {"job_id": job_id}


def _run_url_job(job_id: str, url: str, model_id: str, language: str, task: str):
    """Baixa o áudio do link e, em seguida, roda a transcrição normal."""
    job = JOBS.get(job_id)
    if not job:
        return
    job["status"] = "fetching"
    job["logs"].append("Preparando o download do link…")
    try:
        path, title = transcriber.download_media(
            url, UPLOAD_DIR, job_id, log=lambda m: job["logs"].append(m))
        job["path"] = path
        ext = os.path.splitext(path)[1]
        job["name"] = f"{title}{ext}" if title else os.path.basename(path)
        job["size"] = os.path.getsize(path)
        job["logs"].append(f"Baixado ✓ ({_fmt_mb(job['size'])}) — iniciando transcrição…")
    except Exception as exc:
        job["status"] = "error"
        job["error"] = str(exc)
        return
    _run_job(job_id, model_id, language, task)


def _fmt_mb(size: int) -> str:
    mb = size / (1024 * 1024)
    return f"{mb:.0f} MB" if mb >= 1 else f"{size / 1024:.0f} KB"


def _run_job(job_id: str, model_id: str, language: str, task: str):
    """Worker em segundo plano. Roda mesmo se o cliente fechar a página."""
    job = JOBS.get(job_id)
    if not job:
        return
    job["status"] = "queued"
    if transcriber.transcribe_lock.locked():
        job["logs"].append("Na fila — aguardando outra transcrição terminar…")
    transcriber.transcribe_lock.acquire()  # bloqueia → vira fila natural
    try:
        if JOBS.get(job_id) is not job:  # foi apagado enquanto esperava
            return
        job["status"] = "running"

        def log(msg):
            job["logs"].append(msg)

        for event in transcriber.transcribe(job["path"], model_id, language,
                                             task, log=log):
            t = event["type"]
            if t == "start":
                job["duration"] = event["duration"]
                job["detected_lang"] = event["language"]
                job["lang_prob"] = event.get("language_prob")
                job["device"] = event["device"]
                job["compute_type"] = event["compute_type"]
            elif t == "segment":
                job["segments"].append({
                    "start": event["start"], "end": event["end"],
                    "text": event["text"], "progress": event["progress"],
                    "elapsed": event["elapsed"], "eta": event["eta"],
                })
                job["progress"] = event["progress"]
                job["elapsed"] = event["elapsed"]
                job["eta"] = event["eta"]
            elif t == "done":
                _save_results(job_id, job, event)
                job["text"] = event["text"]
                job["elapsed"] = event["elapsed"]
                job["speed"] = event["speed"]
                job["progress"] = 1.0
                job["eta"] = 0.0
                job["status"] = "done"
    except Exception as exc:
        job["status"] = "error"
        job["error"] = str(exc)
        try:
            os.remove(job["path"])  # apaga o áudio mesmo em erro
        except OSError:
            pass
    finally:
        transcriber.touch()  # a contagem para descarregar o modelo começa ao fim da transcrição
        transcriber.transcribe_lock.release()


@app.post("/api/transcribe/{job_id}/start")
def transcribe_start(job_id: str, model: str = "", language: str = "auto",
                     task: str = "transcribe", _: bool = Depends(require_auth)):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Arquivo não encontrado (reenvie)")
    if job["status"] in ("queued", "running"):
        return {"ok": True, "status": job["status"]}
    model_id = (model if model in transcriber.MODELS_BY_ID
                else transcriber.DEFAULT_MODEL)
    job.update(model=model_id, language=language, task=task, segments=[],
               logs=[], error=None, progress=0.0, text=None,
               duration=None, status="queued")
    threading.Thread(target=_run_job, args=(job_id, model_id, language, task),
                     daemon=True).start()
    return {"ok": True, "status": "queued", "model": model_id}


@app.get("/api/transcribe/{job_id}/status")
def transcribe_status(job_id: str, _: bool = Depends(require_auth)):
    job = JOBS.get(job_id)
    if job:
        return {"found": True, "status": job["status"], "name": job["name"],
                "progress": job["progress"], "model": job["model"],
                "error": job.get("error")}
    meta = _load_meta(job_id) if _ID_RE.match(job_id) else None
    if meta:
        return {"found": True, "status": "done",
                "name": meta.get("orig_name"), "progress": 1.0}
    return {"found": False}


@app.get("/api/transcribe/{job_id}/stream")
def transcribe_stream(job_id: str, _: bool = Depends(require_auth)):
    if job_id not in JOBS:
        raise HTTPException(404, "Job não encontrado")

    def stream():
        last_seg = 0
        last_log = 0
        sent_start = False
        last_beat = time.time()
        while True:
            job = JOBS.get(job_id)
            if not job:
                yield sse("error", {"message": "Transcrição removida"})
                return
            # heartbeat: proxies/Cloudflare derrubam conexões mudas (~100 s)
            if time.time() - last_beat > 15:
                last_beat = time.time()
                yield ": ping\n\n"
            while last_log < len(job["logs"]):
                yield sse("log", {"message": job["logs"][last_log]})
                last_log += 1
            if not sent_start and job["duration"] is not None:
                sent_start = True
                yield sse("start", {
                    "duration": job["duration"], "language": job["detected_lang"],
                    "language_prob": job["lang_prob"], "device": job["device"],
                    "compute_type": job["compute_type"], "model": job["model"],
                    "name": job["name"],
                })
            while last_seg < len(job["segments"]):
                yield sse("segment", job["segments"][last_seg])
                last_seg += 1
            if job["status"] == "done":
                yield sse("done", {
                    "text": job["text"], "elapsed": job["elapsed"],
                    "duration": job["duration"], "speed": job["speed"],
                    "job_id": job_id,
                })
                return
            if job["status"] == "error":
                yield sse("error", {"message": job["error"] or "falha"})
                return
            time.sleep(0.4)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers=_sse_headers())


def _save_results(job_id: str, job: dict, done: dict):
    base = os.path.splitext(job["name"])[0] or "transcricao"
    with open(os.path.join(RESULT_DIR, f"{job_id}.txt"), "w",
              encoding="utf-8") as fh:
        fh.write(transcriber.to_lines(done["text"]))
    with open(os.path.join(RESULT_DIR, f"{job_id}.srt"), "w",
              encoding="utf-8") as fh:
        fh.write(done["srt"])
    meta = {
        "job_id": job_id, "base": base, "orig_name": job["name"],
        "date": time.time(), "model": job.get("model"),
        "language": job.get("detected_lang"), "duration": done.get("duration"),
        "elapsed": done.get("elapsed"), "speed": done.get("speed"),
        "chars": len(done["text"]), "segments": len(done.get("segments", [])),
    }
    if job.get("playlist_id"):
        meta["playlist_id"] = job["playlist_id"]
        meta["playlist_index"] = job.get("playlist_index")
    if job.get("source_url"):
        meta["source_url"] = job["source_url"]
    with open(_meta_path(job_id), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False)
    job["base"] = base
    try:
        os.remove(job["path"])  # áudio enviado é apagado; ficam só os resultados
    except OSError:
        pass


@app.get("/api/result/{job_id}.{ext}")
def download_result(job_id: str, ext: str, _: bool = Depends(require_auth)):
    _check_id(job_id)
    if ext not in ("txt", "srt"):
        raise HTTPException(404, "Formato inválido")
    path = os.path.join(RESULT_DIR, f"{job_id}.{ext}")
    if not os.path.isfile(path):
        raise HTTPException(404, "Resultado não encontrado")
    base = (_load_meta(job_id) or {}).get("base", "transcricao")
    if ext == "txt":
        # Reformata na hora (uma frase por linha), cobrindo também os .txt antigos.
        with open(path, encoding="utf-8") as fh:
            body = transcriber.to_lines(fh.read())
        ascii_base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("_") or "transcricao"
        disp = (f"attachment; filename=\"{ascii_base}.txt\"; "
                f"filename*=UTF-8''{quote(base + '.txt')}")
        return PlainTextResponse(body, headers={"Content-Disposition": disp})
    return FileResponse(path, media_type="text/plain; charset=utf-8",
                        filename=f"{base}.{ext}")


# --------------------------------------------------------------------------
# Resumo (LLM) de uma transcrição — sob demanda, salvo como .summary.md
# --------------------------------------------------------------------------
def _summary_md_path(job_id: str, style: str = summarizer.DEFAULT_STYLE) -> str:
    return os.path.join(RESULT_DIR, f"{job_id}.{style}.summary.md")


def _legacy_summary_path(job_id: str) -> str:
    return os.path.join(RESULT_DIR, f"{job_id}.summary.md")


def _summary_file_for(job_id: str, style: str) -> str | None:
    """Caminho do resumo salvo para (job, estilo), com fallback ao formato antigo."""
    p = _summary_md_path(job_id, style)
    if os.path.isfile(p):
        return p
    legacy = _legacy_summary_path(job_id)
    if os.path.isfile(legacy):
        return legacy
    return None


def _summary_styles_on_disk(job_id: str) -> list[str]:
    found = [s for s in summarizer.SUMMARY_STYLES
             if os.path.isfile(_summary_md_path(job_id, s))]
    if not found and os.path.isfile(_legacy_summary_path(job_id)):
        found = [summarizer.DEFAULT_STYLE]
    return found


def _transcript_for(job_id: str) -> str | None:
    job = JOBS.get(job_id)
    if job and job.get("text"):
        return job["text"]
    txt_path = os.path.join(RESULT_DIR, f"{job_id}.txt")
    if os.path.isfile(txt_path):
        with open(txt_path, encoding="utf-8") as fh:
            return fh.read()
    return None


def _summary_markdown(name: str, meta: dict, body: str, style: str) -> str:
    when = time.strftime("%d/%m/%Y %H:%M", time.localtime(meta.get("date") or time.time()))
    model = meta.get("summary_model") or ""
    label = summarizer.SUMMARY_STYLES.get(style, {}).get("label", "")
    head = f"# Resumo — {name}\n\n> Gerado por audioTXT · {when}"
    if label:
        head += f" · {label}"
    if model:
        head += f" · modelo {model}"
    return f"{head}\n\n{body.strip()}\n"


def _run_summary(job_id: str, text: str, model_id: str, style: str):
    sj = SUMMARY_JOBS[job_id]
    try:
        body = summarizer.summarize(text, model_id, style,
                                    log=lambda m: sj["logs"].append(m))
        # salva só o corpo; o cabeçalho é montado no download
        with open(_summary_md_path(job_id, style), "w", encoding="utf-8") as fh:
            fh.write(body.strip() + "\n")
        meta = _load_meta(job_id)
        if meta:
            meta["has_summary"] = True
            meta["summary_model"] = model_id
            summaries = meta.get("summaries") or {}
            summaries[style] = model_id
            meta["summaries"] = summaries
            with open(_meta_path(job_id), "w", encoding="utf-8") as fh:
                json.dump(meta, fh, ensure_ascii=False)
        sj["body"] = body.strip()
        sj["status"] = "done"
    except Exception as exc:
        sj["status"] = "error"
        sj["error"] = str(exc)
    finally:
        summarizer.touch()


def _norm_style(style: str) -> str:
    return style if style in summarizer.SUMMARY_STYLES else summarizer.DEFAULT_STYLE


@app.get("/api/summary/styles")
def list_summary_styles(_: bool = Depends(require_auth)):
    return {"styles": summarizer.styles_catalog(), "default": summarizer.DEFAULT_STYLE}


@app.get("/api/summarize/active")
def summaries_active(_: bool = Depends(require_auth)):
    jobs = [{"job_id": jid, "style": sj.get("style", summarizer.DEFAULT_STYLE)}
            for jid, sj in SUMMARY_JOBS.items() if sj.get("status") == "running"]
    return {"jobs": jobs}


@app.post("/api/summarize/{job_id}")
def summarize_start(job_id: str, model: str = "", style: str = summarizer.DEFAULT_STYLE,
                    _: bool = Depends(require_auth)):
    _check_id(job_id)
    style = _norm_style(style)
    text = _transcript_for(job_id)
    if not text or not text.strip():
        raise HTTPException(404, "Transcrição não encontrada para resumir.")
    model_id = model if model in summarizer.SUMMARY_BY_ID else summarizer.DEFAULT_MODEL
    if not summarizer.is_downloaded(model_id):
        raise HTTPException(400, "Baixe o modelo de resumo primeiro (aba Modelos).")
    sj = SUMMARY_JOBS.get(job_id)
    if sj and sj["status"] == "running":
        return {"ok": True, "status": "running", "style": sj.get("style", style)}
    SUMMARY_JOBS[job_id] = {"status": "running", "logs": [], "body": None,
                            "error": None, "model": model_id, "style": style}
    threading.Thread(target=_run_summary, args=(job_id, text, model_id, style),
                     daemon=True).start()
    return {"ok": True, "status": "running", "model": model_id, "style": style}


@app.get("/api/summarize/{job_id}/stream")
def summarize_stream(job_id: str, _: bool = Depends(require_auth)):
    if job_id not in SUMMARY_JOBS:
        raise HTTPException(404, "Resumo não encontrado")

    def stream():
        last_log = 0
        while True:
            sj = SUMMARY_JOBS.get(job_id)
            if not sj:
                yield sse("error", {"message": "Resumo removido"})
                return
            style = sj.get("style", summarizer.DEFAULT_STYLE)
            while last_log < len(sj["logs"]):
                yield sse("log", {"message": sj["logs"][last_log], "style": style})
                last_log += 1
            if sj["status"] == "done":
                yield sse("done", {"md": sj["body"], "job_id": job_id, "style": style})
                return
            if sj["status"] == "error":
                yield sse("error", {"message": sj["error"] or "falha", "style": style})
                return
            time.sleep(0.4)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers=_sse_headers())


@app.get("/api/summary/{job_id}/view")
def view_summary(job_id: str, style: str = summarizer.DEFAULT_STYLE,
                 _: bool = Depends(require_auth)):
    _check_id(job_id)
    style = _norm_style(style)
    path = _summary_file_for(job_id, style)
    if not path:
        raise HTTPException(404, "Resumo não encontrado")
    with open(path, encoding="utf-8") as fh:
        body = fh.read()
    # arquivos antigos guardavam o cabeçalho junto; tira para exibir só o corpo
    body = re.sub(r"^#\s*Resumo —.*?\n\n>[^\n]*\n\n", "", body, count=1, flags=re.S)
    return {"job_id": job_id, "style": style, "md": body.strip()}


@app.get("/api/summary/{job_id}.md")
def download_summary(job_id: str, style: str = summarizer.DEFAULT_STYLE,
                     _: bool = Depends(require_auth)):
    _check_id(job_id)
    style = _norm_style(style)
    path = _summary_file_for(job_id, style)
    if not path:
        raise HTTPException(404, "Resumo não encontrado")
    with open(path, encoding="utf-8") as fh:
        body = fh.read().strip()
    meta = _load_meta(job_id) or {}
    name = os.path.splitext(meta.get("base") or "transcrição")[0]
    meta_head = dict(meta)
    mid = (meta.get("summaries") or {}).get(style) or meta.get("summary_model")
    if mid in summarizer.SUMMARY_BY_ID:
        meta_head["summary_model"] = summarizer.SUMMARY_BY_ID[mid]["label"]
    # arquivos novos guardam só o corpo; os antigos já vêm com cabeçalho
    full = body if body.lstrip().startswith("# Resumo") else \
        _summary_markdown(name, meta_head, body, style)
    base = os.path.splitext(meta.get("base", "resumo"))[0] or "resumo"
    suffix = "-resumo" if style == summarizer.DEFAULT_STYLE else f"-resumo-{style}"
    ascii_base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("_") or "resumo"
    disp = (f"attachment; filename=\"{ascii_base}{suffix}.md\"; "
            f"filename*=UTF-8''{quote(base + suffix + '.md')}")
    return PlainTextResponse(full, media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": disp})


@app.delete("/api/summary/{job_id}")
def delete_summary(job_id: str, style: str = "", _: bool = Depends(require_auth)):
    """Apaga o resumo de um estilo (ou todos, se style vazio). Recusa se em curso."""
    _check_id(job_id)
    sj = SUMMARY_JOBS.get(job_id)
    if sj and sj.get("status") == "running":
        raise HTTPException(409, "Resumo em andamento — aguarde terminar.")
    targets = [style] if style in summarizer.SUMMARY_STYLES else list(summarizer.SUMMARY_STYLES)
    removed = False
    for s in targets:
        p = _summary_md_path(job_id, s)
        if os.path.isfile(p):
            os.remove(p)
            removed = True
    if not style:  # exclusão total: remove também o formato antigo
        legacy = _legacy_summary_path(job_id)
        if os.path.isfile(legacy):
            os.remove(legacy)
            removed = True
    meta = _load_meta(job_id)
    if meta:
        sums = meta.get("summaries") or {}
        if style:
            sums.pop(style, None)
        else:
            sums = {}
        meta["summaries"] = sums
        meta["has_summary"] = bool(_summary_styles_on_disk(job_id))
        with open(_meta_path(job_id), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False)
    SUMMARY_JOBS.pop(job_id, None)
    return {"ok": True, "removed": removed}


# --------------------------------------------------------------------------
# Histórico de transcrições (persistido em /data/results)
# --------------------------------------------------------------------------
@app.get("/api/history")
def history(_: bool = Depends(require_auth)):
    items = []
    for fn in os.listdir(RESULT_DIR):
        if fn.endswith(".json"):
            meta = _load_meta(fn[:-5])
            if meta:
                items.append(meta)
    items.sort(key=lambda m: m.get("date", 0), reverse=True)
    return {"items": items}


@app.get("/api/history/{job_id}")
def history_item(job_id: str, _: bool = Depends(require_auth)):
    _check_id(job_id)
    meta = _load_meta(job_id)
    if not meta:
        raise HTTPException(404, "Não encontrado")
    txt_path = os.path.join(RESULT_DIR, f"{job_id}.txt")
    text = ""
    if os.path.isfile(txt_path):
        with open(txt_path, encoding="utf-8") as fh:
            text = fh.read()
    out = dict(meta)
    out["text"] = transcriber.to_lines(text)
    return out


@app.delete("/api/history/{job_id}")
def history_delete(job_id: str, _: bool = Depends(require_auth)):
    _check_id(job_id)
    removed = False
    for ext in ("txt", "srt", "json"):
        p = os.path.join(RESULT_DIR, f"{job_id}.{ext}")
        if os.path.isfile(p):
            os.remove(p)
            removed = True
    for s in summarizer.SUMMARY_STYLES:
        p = _summary_md_path(job_id, s)
        if os.path.isfile(p):
            os.remove(p)
    legacy = _legacy_summary_path(job_id)
    if os.path.isfile(legacy):
        os.remove(legacy)
    JOBS.pop(job_id, None)
    SUMMARY_JOBS.pop(job_id, None)
    return {"ok": True, "removed": removed}


# --------------------------------------------------------------------------
# Playlists — transcreve todos os vídeos de uma playlist, um por vez, e agrupa
# os resultados. O estado fica em /data/results/playlists/<id>.json, então
# sobrevive a reload da página e (parcialmente) a reinício do servidor.
# --------------------------------------------------------------------------
PLAYLIST_DIR = os.path.join(RESULT_DIR, "playlists")
os.makedirs(PLAYLIST_DIR, exist_ok=True)
PLAYLISTS: dict[str, dict] = {}
_pl_lock = threading.RLock()
PLAYLIST_PAUSE = float(os.environ.get("AUDIOTXT_PLAYLIST_PAUSE", "3"))
_ITEM_ACTIVE = ("fetching", "queued", "running")


def _pl_path(pid: str) -> str:
    return os.path.join(PLAYLIST_DIR, f"{pid}.json")


def _pl_save(pl: dict):
    with _pl_lock:
        if PLAYLISTS.get(pl["id"]) is not pl:  # apagada: não recria o arquivo
            return
        tmp = _pl_path(pl["id"]) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(pl, fh, ensure_ascii=False)
        os.replace(tmp, _pl_path(pl["id"]))


def _pl_load_all():
    """Carrega as playlists do disco. As que estavam rodando quando o servidor
    caiu ficam como 'interrompida' (dá para retomar pela tela)."""
    for fn in os.listdir(PLAYLIST_DIR):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(PLAYLIST_DIR, fn), encoding="utf-8") as fh:
                pl = json.load(fh)
        except Exception:
            continue
        changed = False
        for it in pl.get("items", []):
            if it.get("status") in _ITEM_ACTIVE:
                it["status"] = "pending"
                it["job_id"] = None
                changed = True
        if pl.get("status") == "running":
            pl["status"] = "interrupted"
            changed = True
        pl.pop("cancel", None)
        PLAYLISTS[pl["id"]] = pl
        if changed:
            _pl_save(pl)


_pl_load_all()


def _pl_get(pid: str) -> dict:
    _check_id(pid)
    pl = PLAYLISTS.get(pid)
    if not pl:
        raise HTTPException(404, "Playlist não encontrada")
    return pl


def _pl_counts(pl: dict) -> dict:
    c = {"total": 0, "done": 0, "error": 0, "pending": 0, "active": 0, "skipped": 0}
    for it in pl["items"]:
        c["total"] += 1
        st = it.get("status")
        if st == "done":
            c["done"] += 1
        elif st == "error":
            c["error"] += 1
        elif st == "skipped":
            c["skipped"] += 1
        elif st in _ITEM_ACTIVE:
            c["active"] += 1
        else:
            c["pending"] += 1
    return c


def _pl_view(pl: dict) -> dict:
    """Estado da playlist para o front, com o progresso ao vivo do vídeo atual."""
    out = {k: v for k, v in pl.items() if k != "items"}
    items = []
    for it in pl["items"]:
        row = dict(it)
        job = JOBS.get(it.get("job_id") or "")
        if job and it.get("status") in _ITEM_ACTIVE:
            row["status"] = job["status"] if job["status"] in _ITEM_ACTIVE else it["status"]
            row["progress"] = job.get("progress") or 0.0
            row["eta"] = job.get("eta")
            row["stage"] = job["logs"][-1] if job["logs"] else ""
            row["device"] = job.get("device")
        items.append(row)
    out["items"] = items
    out["counts"] = _pl_counts(pl)
    return out


def _run_playlist(pid: str):
    """Worker: um vídeo de cada vez, na ordem. Um erro não para os outros."""
    pl = PLAYLISTS.get(pid)
    if not pl:
        return
    first = True
    for it in pl["items"]:
        if PLAYLISTS.get(pid) is not pl:  # apagada no meio
            return
        if pl.get("cancel"):
            break
        if it["status"] != "pending":
            continue
        if not first and PLAYLIST_PAUSE > 0:
            time.sleep(PLAYLIST_PAUSE)  # respiro entre downloads (evita bloqueio do YouTube)
            if pl.get("cancel") or PLAYLISTS.get(pid) is not pl:
                break
        first = False
        job_id = uuid.uuid4().hex
        job = _new_job(job_id, "", it["title"], 0, status="fetching")
        job.update(model=pl["model"], language=pl["language"], task=pl["task"],
                   source_url=it["url"], playlist_id=pid,
                   playlist_index=it["index"])
        JOBS[job_id] = job
        it.update(job_id=job_id, status="fetching", error=None)
        _pl_save(pl)
        try:
            _run_url_job(job_id, it["url"], pl["model"], pl["language"], pl["task"])
        except Exception as exc:  # garantia extra; _run_url_job já trata erros
            job["status"] = "error"
            job["error"] = str(exc)
        if job["status"] == "done":
            it["status"] = "done"
            it["chars"] = len(job.get("text") or "")
            it["elapsed"] = job.get("elapsed")
            if job.get("duration"):
                it["duration"] = job["duration"]
            JOBS.pop(job_id, None)  # libera a memória (o resultado já está em disco)
        else:
            it["status"] = "error"
            it["error"] = (job.get("error") or "falha")[:400]
        _pl_save(pl)
    if PLAYLISTS.get(pid) is not pl:
        return
    cancelled = bool(pl.get("cancel"))
    for it in pl["items"]:
        if cancelled and it["status"] == "pending":
            it["status"] = "skipped"
    pl["status"] = "cancelled" if cancelled else "done"
    pl.pop("cancel", None)
    pl["finished"] = time.time()
    _pl_save(pl)


def _pl_start(pl: dict):
    pl["status"] = "running"
    pl.pop("cancel", None)
    _pl_save(pl)
    threading.Thread(target=_run_playlist, args=(pl["id"],), daemon=True).start()


_URL_SPLIT_RE = re.compile(r"[\s,]+|(?<=\S)(?=https?://)")


def _split_urls(raw) -> list[str]:
    """Aceita lista ou texto com links separados por espaço, vírgula ou quebra de linha."""
    parts = raw if isinstance(raw, list) else _URL_SPLIT_RE.split(str(raw or ""))
    out, seen = [], set()
    for u in parts:
        u = str(u or "").strip().strip(",;")
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


@app.post("/api/playlist/probe")
def playlist_probe(data: dict, _: bool = Depends(require_auth)):
    """Lê a lista de vídeos (sem baixar) de um ou vários links.

    Cada playlist vira um grupo; os links de vídeo avulsos vão juntos para um
    grupo "Vídeos". Um link com erro não derruba os outros.
    """
    urls = _split_urls(data.get("urls") or data.get("url"))
    if not urls:
        raise HTTPException(400, "Cole ao menos um link.")
    if len(urls) > 100:
        raise HTTPException(400, "Muitos links de uma vez (máx. 100).")
    bad = [u for u in urls if not re.match(r"^https?://", u, re.I)]
    if bad:
        raise HTTPException(400, f"Link inválido: {bad[0][:80]}")

    def probe(u):
        try:
            return u, transcriber.probe_playlist(u), None
        except RuntimeError as exc:
            return u, None, str(exc)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(4, len(urls))) as ex:
        results = list(ex.map(probe, urls))  # mantém a ordem colada

    groups, errors, seen = [], [], set()
    loose = {"title": "Vídeos avulsos", "url": "", "kind": "videos", "entries": []}
    dupes = 0
    for u, info, err in results:
        if err:
            errors.append({"url": u, "error": err})
            continue
        is_list = transcriber.looks_like_playlist(u) and (info["count"] > 1 or
                                                          not re.search(r"[?&]v=", u))
        fresh = []
        for e in info["entries"]:
            key = e["id"] or e["url"]
            if key in seen:
                dupes += 1
                continue
            seen.add(key)
            fresh.append(e)
        if is_list:
            groups.append({"title": info["title"], "url": u, "kind": "playlist",
                           "entries": fresh})
        else:
            loose["entries"].extend(fresh)
            if not loose.get("_pos"):
                loose["_pos"] = len(groups) + 1  # posição do 1º avulso entre os grupos
    if loose["entries"]:
        groups.insert(loose.pop("_pos") - 1, loose)
    groups = [g for g in groups if g["entries"]]
    if not groups:
        msg = errors[0]["error"] if errors else "Nenhum vídeo encontrado."
        raise HTTPException(400, msg)

    lists = [g for g in groups if g["kind"] == "playlist"]
    count = sum(len(g["entries"]) for g in groups)
    if len(groups) == 1 and lists:
        title = lists[0]["title"]
    elif lists:
        title = " + ".join(g["title"] for g in lists)
        if len(title) > 120:
            title = f"{lists[0]['title']} + {len(groups) - 1} outras"
    else:
        title = f"Seleção de {count} vídeos" if count > 1 else groups[0]["entries"][0]["title"]
    single = urls[0] if len(urls) == 1 else ""
    m = re.search(r"[?&]v=([\w-]{6,})", single)
    return {"title": title[:160], "count": count, "groups": groups, "errors": errors,
            "duplicates": dupes, "video_id": m.group(1) if m else None}


@app.post("/api/playlist/submit")
async def playlist_submit(request: Request, _: bool = Depends(require_auth)):
    data = await request.json()
    entries = data.get("items") or []
    if not isinstance(entries, list) or not entries:
        raise HTTPException(400, "Selecione ao menos um vídeo.")
    model = str(data.get("model") or "")
    model_id = model if model in transcriber.MODELS_BY_ID else transcriber.DEFAULT_MODEL
    # grupos (playlists coladas juntas); cada item aponta para o seu
    groups = []
    for g in (data.get("groups") or [])[:100]:
        if isinstance(g, dict):
            groups.append({"title": str(g.get("title") or "Grupo").strip()[:160] or "Grupo",
                           "url": str(g.get("url") or "")[:500],
                           "kind": "playlist" if g.get("kind") == "playlist" else "videos"})
    items = []
    for e in entries[:1000]:
        if not isinstance(e, dict):
            continue
        url = str(e.get("url") or "").strip()
        if not re.match(r"^https?://", url, re.I):
            continue
        dur = e.get("duration")
        grp = e.get("group")
        grp = grp if isinstance(grp, int) and 0 <= grp < len(groups) else None
        items.append({
            "index": len(items) + 1, "video_id": str(e.get("id") or "")[:64],
            "group": grp,
            "title": str(e.get("title") or "vídeo").strip()[:160] or "vídeo",
            "url": url, "duration": dur if isinstance(dur, (int, float)) else None,
            "status": "pending", "job_id": None, "error": None,
        })
    if not items:
        raise HTTPException(400, "Nenhum link válido na seleção.")
    pid = uuid.uuid4().hex
    pl = {
        "id": pid, "title": str(data.get("title") or "Playlist").strip()[:160] or "Playlist",
        "url": str(data.get("url") or "")[:500], "created": time.time(),
        "model": model_id, "language": str(data.get("language") or "auto"),
        "task": str(data.get("task") or "transcribe"), "status": "running",
        "items": items,
    }
    used = {it["group"] for it in items if it["group"] is not None}
    if len(groups) > 1 and len(used) > 1:
        pl["groups"] = groups
    else:  # um grupo só: playlist "plana", como antes
        for it in items:
            it.pop("group", None)
    PLAYLISTS[pid] = pl
    _pl_start(pl)
    return {"playlist_id": pid, "count": len(items)}


@app.get("/api/playlists")
def playlists_list(_: bool = Depends(require_auth)):
    out = [_pl_view(pl) for pl in list(PLAYLISTS.values())]
    out.sort(key=lambda p: p.get("created", 0), reverse=True)
    return {"items": out}


@app.get("/api/playlist/active")
def playlists_active(_: bool = Depends(require_auth)):
    ids = [pid for pid, pl in list(PLAYLISTS.items()) if pl.get("status") == "running"]
    return {"ids": ids}


@app.get("/api/playlist/{pid}")
def playlist_get(pid: str, _: bool = Depends(require_auth)):
    return _pl_view(_pl_get(pid))


@app.post("/api/playlist/{pid}/cancel")
def playlist_cancel(pid: str, _: bool = Depends(require_auth)):
    """Para depois do vídeo atual (o que está no meio termina normalmente)."""
    pl = _pl_get(pid)
    if pl.get("status") == "running":
        pl["cancel"] = True
        _pl_save(pl)
    elif pl.get("status") == "interrupted":
        for it in pl["items"]:
            if it["status"] == "pending":
                it["status"] = "skipped"
        pl["status"] = "cancelled"
        _pl_save(pl)
    return {"ok": True}


@app.post("/api/playlist/{pid}/resume")
def playlist_resume(pid: str, _: bool = Depends(require_auth)):
    """Retoma os vídeos que faltam e tenta de novo os que falharam."""
    pl = _pl_get(pid)
    if pl.get("status") == "running":
        pl.pop("cancel", None)  # desiste do "parar" pedido antes
        _pl_save(pl)
        return {"ok": True, "status": "running"}
    n = 0
    for it in pl["items"]:
        if it["status"] in ("pending", "skipped", "error"):
            it.update(status="pending", error=None, job_id=None)
            n += 1
    if not n:
        return {"ok": True, "status": pl.get("status"), "requeued": 0}
    _pl_start(pl)
    return {"ok": True, "status": "running", "requeued": n}


@app.delete("/api/playlist/{pid}")
def playlist_delete(pid: str, _: bool = Depends(require_auth)):
    """Apaga a playlist e todas as transcrições dela."""
    pl = _pl_get(pid)
    pl["cancel"] = True
    with _pl_lock:
        PLAYLISTS.pop(pid, None)
        try:
            os.remove(_pl_path(pid))
        except OSError:
            pass
    for it in pl["items"]:
        jid = it.get("job_id")
        if not (jid and _ID_RE.match(jid)):
            continue
        job = JOBS.get(jid)
        if job and job["status"] in _ITEM_ACTIVE:
            continue  # o vídeo em andamento termina e fica avulso na biblioteca
        history_delete(jid)
    return {"ok": True}


def _safe_fn(name: str, maxlen: int = 90) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name[:maxlen].rstrip(" .")) or "transcricao"


def _pl_done_items(pl: dict) -> list[dict]:
    """Itens concluídos cujo resultado ainda existe em disco."""
    out = []
    for it in pl["items"]:
        jid = it.get("job_id")
        if it.get("status") == "done" and jid and _ID_RE.match(jid) \
                and os.path.isfile(os.path.join(RESULT_DIR, f"{jid}.txt")):
            out.append(it)
    return out


def _disp(name: str, ext: str) -> str:
    ascii_base = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "playlist"
    return (f"attachment; filename=\"{ascii_base}.{ext}\"; "
            f"filename*=UTF-8''{quote(name + '.' + ext)}")


@app.get("/api/playlist/{pid}/download.zip")
def playlist_zip(pid: str, fmt: str = "both", _: bool = Depends(require_auth)):
    """Um .zip com um arquivo por vídeo (txt, srt ou os dois), numerados na ordem."""
    pl = _pl_get(pid)
    items = _pl_done_items(pl)
    if not items:
        raise HTTPException(404, "Nenhuma transcrição concluída nesta playlist ainda.")
    exts = {"txt": ("txt",), "srt": ("srt",)}.get(fmt, ("txt", "srt"))
    width = max(2, len(str(len(pl["items"]))))
    groups = pl.get("groups") or []
    gw = len(str(len(groups)))
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for it in items:
            base = f"{str(it['index']).zfill(width)} - {_safe_fn(it['title'])}"
            g = it.get("group")
            if groups and isinstance(g, int) and g < len(groups):
                base = f"{str(g + 1).zfill(gw)} - {_safe_fn(groups[g]['title'], 60)}/{base}"
            for ext in exts:
                p = os.path.join(RESULT_DIR, f"{it['job_id']}.{ext}")
                if not os.path.isfile(p):
                    continue
                with open(p, encoding="utf-8") as fh:
                    body = fh.read()
                if ext == "txt":
                    body = transcriber.to_lines(body)
                zf.writestr(f"{base}.{ext}", body)
    buf.seek(0)
    name = _safe_fn(pl["title"])
    return StreamingResponse(buf, media_type="application/zip",
                             headers={"Content-Disposition": _disp(name, "zip")})


@app.get("/api/playlist/{pid}/all.txt")
def playlist_all_txt(pid: str, _: bool = Depends(require_auth)):
    """Um único .txt com todas as transcrições, separadas pelo título de cada vídeo."""
    pl = _pl_get(pid)
    items = _pl_done_items(pl)
    if not items:
        raise HTTPException(404, "Nenhuma transcrição concluída nesta playlist ainda.")
    title = pl["title"]
    parts = [f"{title}\n{'=' * min(80, max(10, len(title)))}\n"]
    if pl.get("url"):
        parts.append(f"{pl['url']}\n")
    parts.append(f"{len(items)} de {len(pl['items'])} vídeos transcritos\n")
    groups = pl.get("groups") or []
    if groups:
        parts.append("\nConteúdo:\n" + "".join(
            f"  {i + 1}. {g['title']}\n" for i, g in enumerate(groups)))
    cur_group = -1
    for it in items:
        g = it.get("group")
        if groups and isinstance(g, int) and g < len(groups) and g != cur_group:
            cur_group = g
            gt = f"[{g + 1}] {groups[g]['title']}"
            parts.append(f"\n\n\n{'#' * min(80, max(10, len(gt)))}\n{gt}\n"
                         f"{groups[g]['url'] + chr(10) if groups[g].get('url') else ''}"
                         f"{'#' * min(80, max(10, len(gt)))}\n")
        with open(os.path.join(RESULT_DIR, f"{it['job_id']}.txt"), encoding="utf-8") as fh:
            body = transcriber.to_lines(fh.read())
        head = f"{it['index']}. {it['title']}"
        parts.append(f"\n\n{head}\n{'-' * min(80, len(head))}\n{it['url']}\n\n{body.strip()}\n")
    return PlainTextResponse("".join(parts),
                             headers={"Content-Disposition": _disp(_safe_fn(title), "txt")})


# --------------------------------------------------------------------------
# Helpers SSE + estáticos
# --------------------------------------------------------------------------
def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _sse_headers() -> dict:
    return {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }


@app.get("/api/health")
def health():
    return {"ok": True}


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
