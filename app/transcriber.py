"""Gerência de modelos Whisper (faster-whisper / CTranslate2) e transcrição.

Carrega na GPU quando possível e cai para CPU automaticamente se a GPU falhar.
Os modelos ficam no cache do Hugging Face (HF_HOME), que é um volume persistente.
"""
from __future__ import annotations

import glob
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

import numpy as np
from faster_whisper import WhisperModel

from . import gpu_lease, metrics

FFMPEG = os.environ.get("AUDIOTXT_FFMPEG", "ffmpeg")
YTDLP = os.environ.get("AUDIOTXT_YTDLP", "yt-dlp")
SAMPLE_RATE = 16000


# ----------------------------------------------------------------------------
# Download de áudio a partir de um link (YouTube e centenas de sites) via yt-dlp.
# Baixa só a melhor trilha de áudio; o ffmpeg decodifica depois na transcrição.
# ----------------------------------------------------------------------------
_PROGRESS_RE = re.compile(r"\[download\]\s+([0-9.]+)%\s+of\s+~?\s*([0-9.]+\s*\w+)")


def _probe_title(url: str) -> str | None:
    try:
        out = subprocess.run(
            [YTDLP, "--no-playlist", "--skip-download", "--print", "%(title)s", url],
            capture_output=True, text=True, timeout=60,
        )
        lines = [l for l in out.stdout.splitlines() if l.strip()]
        if out.returncode == 0 and lines:
            return lines[0].strip()[:120]
    except Exception:
        pass
    return None


def looks_like_playlist(url: str) -> bool:
    """Heurística barata: link com ?list= ou /playlist (YouTube e afins)."""
    return bool(re.search(r"[?&]list=|/playlist\b|/sets/", url or "", re.I))


def probe_playlist(url: str, limit: int = 500) -> dict:
    """Lê a lista de vídeos de uma playlist sem baixar nada (yt-dlp --flat-playlist).

    Devolve {"title", "count", "entries": [{"id","title","url","duration","available"}]}.
    """
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise RuntimeError("Link inválido — use um endereço http/https.")
    # um link de vídeo dentro da playlist (watch?v=…&list=…) → força a playlist
    cmd = [YTDLP, "--flat-playlist", "--yes-playlist", "--dump-single-json",
           "--no-warnings", "--playlist-end", str(limit), url]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise RuntimeError("O YouTube demorou demais para responder. Tente de novo.")
    except OSError as exc:
        raise RuntimeError(f"yt-dlp indisponível no servidor ({exc}).")
    if out.returncode != 0:
        tail = (out.stderr or "").strip().splitlines()
        raise RuntimeError("Não consegui ler esse link (vídeo/playlist privado, inexistente ou "
                           f"link não suportado). {(tail[-1] if tail else '')[-200:]}")
    try:
        data = json.loads(out.stdout)
    except ValueError:
        raise RuntimeError("Resposta inesperada ao ler a playlist.")
    raw = data.get("entries")
    if raw is None:  # não é playlist: um vídeo só
        raw = [data]
    entries = []
    for e in raw:
        if not e:
            continue
        vid = str(e.get("id") or "")
        link = e.get("webpage_url") or e.get("url") or ""
        if not re.match(r"^https?://", link or "", re.I):
            ie = (e.get("ie_key") or e.get("extractor_key") or "").lower()
            if vid and ie.startswith("youtube"):
                link = f"https://www.youtube.com/watch?v={vid}"
            else:
                continue
        title = (e.get("title") or vid or "vídeo").strip()[:160]
        # vídeos privados/apagados aparecem com títulos assim e sem duração
        unavailable = bool(re.match(r"^\[(private|deleted|unavailable)", title, re.I)) \
            or e.get("availability") in ("private", "needs_auth", "subscriber_only")
        dur = e.get("duration")
        entries.append({"id": vid, "title": title, "url": link,
                        "duration": float(dur) if isinstance(dur, (int, float)) else None,
                        "available": not unavailable})
    if not entries:
        raise RuntimeError("Nenhum vídeo encontrado nessa playlist.")
    title = (data.get("title") or "Playlist").strip()[:160]
    return {"title": title, "count": len(entries), "entries": entries}


def download_media(url: str, dest_dir: str, job_id: str,
                   log=lambda *_: None) -> tuple[str, str | None]:
    """Baixa o áudio do link para dest_dir/<job_id>.<ext> e devolve (caminho, título).

    O progresso é reportado por log(). Levanta RuntimeError em caso de falha.
    """
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise RuntimeError("Link inválido — use um endereço http/https.")

    log("Lendo informações do link…")
    title = _probe_title(url)
    if title:
        log(f"Encontrado: {title}")

    out_tmpl = os.path.join(dest_dir, f"{job_id}.%(ext)s")
    cmd = [
        YTDLP, "--no-playlist", "--newline", "--no-part", "--no-cache-dir",
        "--force-overwrites", "-f", "bestaudio/best", "-o", out_tmpl, url,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)
    last_pct = -1
    tail: list[str] = []
    for line in proc.stdout:  # type: ignore[union-attr]
        line = line.rstrip()
        if not line:
            continue
        tail.append(line)
        del tail[:-8]
        m = _PROGRESS_RE.search(line)
        if m:
            pct = int(float(m.group(1)))
            if pct != last_pct:
                last_pct = pct
                log(f"Baixando o áudio… {pct}% de {m.group(2).replace(' ', '')}")
        elif line.startswith(("[ExtractAudio]", "[Merger]", "[FixupM4a]")):
            log("Preparando o áudio baixado…")
    rc = proc.wait()
    if rc != 0:
        detail = (tail[-1] if tail else "")[-200:]
        raise RuntimeError(
            "Não consegui baixar desse link (vídeo privado, indisponível ou "
            f"site não suportado).{(' ' + detail) if detail else ''}")

    found = [f for f in glob.glob(os.path.join(dest_dir, f"{job_id}.*"))
             if not f.endswith((".part", ".ytdl"))]
    if not found:
        raise RuntimeError("Download concluído, mas nenhum arquivo foi gerado.")
    return found[0], title


def load_audio(path: str) -> np.ndarray:
    """Decodifica qualquer áudio/vídeo para PCM mono 16 kHz float32 via ffmpeg.

    Passar o array direto ao faster-whisper evita o decodificador PyAV (cujo
    `av.open` varia de assinatura entre versões) e aceita qualquer formato.
    """
    cmd = [
        FFMPEG, "-nostdin", "-threads", "0", "-i", path,
        "-f", "s16le", "-ac", "1", "-acodec", "pcm_s16le",
        "-ar", str(SAMPLE_RATE), "-",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")[-500:]
        raise RuntimeError(f"Falha ao ler o áudio (ffmpeg): {err}")
    audio = np.frombuffer(proc.stdout, np.int16).astype(np.float32) / 32768.0
    return audio

# Catálogo de modelos. "repo" é o id no Hugging Face (formato CTranslate2).
# "size_mb" é aproximado, só para a barra de download.
MODELS: list[dict] = [
    {"id": "tiny", "repo": "Systran/faster-whisper-tiny", "size_mb": 75,
     "label": "Tiny", "desc": "Mais rápido, menor precisão (~1 GB VRAM)"},
    {"id": "base", "repo": "Systran/faster-whisper-base", "size_mb": 145,
     "label": "Base", "desc": "Rápido, leve (~1 GB VRAM)"},
    {"id": "small", "repo": "Systran/faster-whisper-small", "size_mb": 484,
     "label": "Small", "desc": "Bom equilíbrio (~2 GB VRAM)"},
    {"id": "medium", "repo": "Systran/faster-whisper-medium", "size_mb": 1530,
     "label": "Medium", "desc": "Preciso (~5 GB VRAM)"},
    {"id": "large-v3-turbo", "repo": "deepdml/faster-whisper-large-v3-turbo-ct2",
     "size_mb": 1620, "label": "Large v3 Turbo",
     "desc": "Rápido e muito preciso — recomendado p/ 16 GB (~6 GB VRAM)"},
    {"id": "large-v3", "repo": "Systran/faster-whisper-large-v3", "size_mb": 3090,
     "label": "Large v3", "desc": "Máxima precisão (~10 GB VRAM)"},
]
MODELS_BY_ID = {m["id"]: m for m in MODELS}

DEFAULT_MODEL = os.environ.get("AUDIOTXT_DEFAULT_MODEL", "large-v3-turbo")
if DEFAULT_MODEL not in MODELS_BY_ID:
    DEFAULT_MODEL = "large-v3-turbo"

HF_HOME = os.environ.get("HF_HOME", "/data/hf")


def _cache_dir_for(repo: str) -> str:
    folder = "models--" + repo.replace("/", "--")
    return os.path.join(HF_HOME, "hub", folder)


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                fp = os.path.join(root, f)
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
            except OSError:
                pass
    return total


def is_downloaded(model_id: str) -> bool:
    m = MODELS_BY_ID.get(model_id)
    if not m:
        return False
    d = _cache_dir_for(m["repo"])
    if not os.path.isdir(d):
        return False
    # exige ao menos o model.bin baixado
    return _dir_size(d) > 20 * 1024 * 1024


def catalog() -> list[dict]:
    out = []
    for m in MODELS:
        out.append({
            "id": m["id"],
            "label": m["label"],
            "desc": m["desc"],
            "size_mb": m["size_mb"],
            "downloaded": is_downloaded(m["id"]),
        })
    return out


def delete_model(model_id: str) -> bool:
    """Apaga do disco o modelo (completo ou baixado pela metade)."""
    m = MODELS_BY_ID.get(model_id)
    if not m:
        return False
    removed = False
    d = _cache_dir_for(m["repo"])
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
        removed = True
    # remove também o lock correspondente, se houver
    lock = os.path.join(HF_HOME, "hub", ".locks",
                        "models--" + m["repo"].replace("/", "--"))
    if os.path.isdir(lock):
        shutil.rmtree(lock, ignore_errors=True)
    return removed


# ----------------------------------------------------------------------------
# Download em subprocesso (cancelável) com barra de progresso desligada.
# Medimos o tamanho do cache para mostrar o avanço; o subprocesso pode ser morto.
# ----------------------------------------------------------------------------
_DL_SCRIPT = (
    "import sys;"
    "from huggingface_hub.utils import disable_progress_bars;"
    "disable_progress_bars();"
    "from huggingface_hub import snapshot_download;"
    "snapshot_download(sys.argv[1], cache_dir=sys.argv[2])"
)


class DownloadJob:
    def __init__(self, model_id: str):
        self.model_id = model_id
        self.repo = MODELS_BY_ID[model_id]["repo"]
        self.total_mb = MODELS_BY_ID[model_id]["size_mb"]
        self.done = False
        self.cancelled = False
        self.error: str | None = None
        self.proc: subprocess.Popen | None = None

    def start(self):
        env = dict(os.environ)
        env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
        env["HF_HOME"] = HF_HOME
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _DL_SCRIPT, self.repo,
             os.path.join(HF_HOME, "hub")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )

    def poll(self):
        """Atualiza done/error. Deve ser chamado periodicamente."""
        if self.proc is None or self.done:
            return
        rc = self.proc.poll()
        if rc is None:
            return
        self.done = True
        if self.cancelled:
            self.error = "cancelado"
        elif rc != 0:
            try:
                err = self.proc.stderr.read().decode("utf-8", "replace")
            except Exception:
                err = ""
            self.error = (err.strip().splitlines() or ["falha no download"])[-1][-300:]

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()
        self.done = True
        delete_model(self.model_id)

    def progress_mb(self) -> float:
        return round(_dir_size(_cache_dir_for(self.repo)) / (1024 * 1024), 1)


# ----------------------------------------------------------------------------
# Carregamento e cache do modelo ativo (só um por vez — poupa VRAM).
# ----------------------------------------------------------------------------
@dataclass
class LoadedModel:
    model_id: str
    device: str
    compute_type: str
    model: WhisperModel


_loaded: LoadedModel | None = None
_load_lock = threading.Lock()
# Impede duas transcrições simultâneas (a GPU não tem memória sobrando).
transcribe_lock = threading.Lock()

# GPU só sob demanda: o modelo é carregado na primeira transcrição e descarregado
# depois de AUDIOTXT_IDLE_UNLOAD_SECONDS sem uso (padrão 5 min; 0 = nunca), para
# liberar a VRAM para outros apps do servidor. A próxima transcrição carrega de novo.
IDLE_UNLOAD_SECONDS = float(os.environ.get("AUDIOTXT_IDLE_UNLOAD_SECONDS", "300") or 0)
_last_used = 0.0


def touch() -> None:
    """Marca o modelo como usado agora (adia a descarga por ociosidade)."""
    global _last_used
    _last_used = time.time()


def unload_model() -> bool:
    """Tira o modelo da memória (e da GPU). Devolve True se havia um carregado."""
    global _loaded
    with _load_lock:
        if _loaded is None:
            return False
        was_gpu = _loaded.device == "cuda"
        _loaded = None
        import gc
        gc.collect()
        if was_gpu:
            gpu_lease.release("whisper")
        return True


def _idle_watcher() -> None:
    while True:
        time.sleep(30)
        if IDLE_UNLOAD_SECONDS <= 0 or _loaded is None:
            continue
        if time.time() - _last_used < IDLE_UNLOAD_SECONDS:
            continue
        # nunca no meio de uma transcrição: só com a fila vazia
        if not transcribe_lock.acquire(blocking=False):
            continue
        try:
            if _loaded is not None and time.time() - _last_used >= IDLE_UNLOAD_SECONDS:
                model_id = _loaded.model_id
                if unload_model():
                    print(f"[audiotxt] {model_id} descarregado após "
                          f"{int(IDLE_UNLOAD_SECONDS)} s sem uso (GPU liberada)", flush=True)
        finally:
            transcribe_lock.release()


threading.Thread(target=_idle_watcher, name="idle-unload", daemon=True).start()


def active_device() -> str:
    return _loaded.device if _loaded else ""


def _is_cuda_error(exc) -> bool:
    """Erro de contexto/dispositivo CUDA (ex.: driver recarregado por outro app)."""
    s = str(exc).lower()
    return any(k in s for k in (
        "device ordinal", "invalid device", "cuda", "cublas", "cudnn",
        "parallel_for", "no cuda-capable", "cuda error", "gpu",
    ))


# Se a GPU falhar (ex.: sem VRAM livre enquanto o container antigo ainda está
# de pé num deploy), espera e tenta de novo antes de cair para a CPU; e, se cair,
# volta para a GPU na próxima transcrição em vez de ficar preso na CPU.
GPU_OOM_RETRIES = int(os.environ.get("AUDIOTXT_GPU_OOM_RETRIES", "4"))
GPU_OOM_WAIT = float(os.environ.get("AUDIOTXT_GPU_OOM_WAIT", "15"))
GPU_RETRY_AFTER = 60.0
_gpu_failed_at = 0.0


def _free_vram_mb() -> float | None:
    try:
        g = (metrics.read_metrics().get("gpus") or [None])[0]
        return float(g["mem_total_mb"]) - float(g["mem_used_mb"]) if g else None
    except Exception:
        return None


def _try_gpu(repo: str, model_id: str, log, retries: int) -> "LoadedModel | None":
    global _gpu_failed_at
    import gc
    # reserva a placa no SYNAPSE (ele descarrega o modelo dele e segura a fila)
    need_mb = MODELS_BY_ID[model_id]["size_mb"] * 1.3 + 1200  # pesos fp16 + ativações
    if not gpu_lease.acquire("whisper", log, free_enough=lambda: (_free_vram_mb() or 0) >= need_mb):
        _gpu_failed_at = time.time()
        gpu_lease.release("whisper")
        return None
    for attempt in range(1, retries + 1):
        try:
            log(f"Carregando {model_id} em cuda (float16)…")
            model = WhisperModel(repo, device="cuda", compute_type="float16")
            log("Modelo pronto em cuda.")
            return LoadedModel(model_id, "cuda", "float16", model)
        except Exception as exc:  # pragma: no cover
            gc.collect()
            oom = "out of memory" in str(exc).lower()
            if oom and attempt < retries:
                log(f"GPU sem memória livre — tentando de novo em {int(GPU_OOM_WAIT)} s "
                    f"({attempt}/{retries - 1})…")
                time.sleep(GPU_OOM_WAIT)
                continue
            log(f"Falha em cuda: {exc}")
            _gpu_failed_at = time.time()
            gpu_lease.release("whisper")
            return None
    gpu_lease.release("whisper")
    return None


def load_model(model_id: str, log=lambda *_: None,
               prefer_cpu: bool = False) -> LoadedModel:
    """Carrega o modelo, reaproveitando se já estiver ativo.

    Tenta GPU (float16) e cai para CPU (int8) se algo falhar. Com
    prefer_cpu=True pula a GPU de vez (usado na recuperação após erro de GPU).
    """
    global _loaded, _gpu_failed_at
    with _load_lock:
        touch()
        want_gpu = (not prefer_cpu) and metrics.gpu_available() and os.environ.get(
            "AUDIOTXT_DEVICE", "auto"
        ) != "cpu"
        repo = MODELS_BY_ID[model_id]["repo"]

        if _loaded and _loaded.model_id == model_id:
            if prefer_cpu and _loaded.device == "cuda":
                pass  # recarrega na CPU (recuperação após erro de GPU)
            elif _loaded.device == "cpu" and want_gpu and \
                    time.time() - _gpu_failed_at > GPU_RETRY_AFTER:
                # caiu para a CPU antes (ex.: GPU sem memória num deploy):
                # tenta voltar para a GPU; se não der, segue com o da CPU.
                gpu = _try_gpu(repo, model_id, log, retries=1)
                if gpu:
                    _loaded = gpu
                return _loaded
            else:
                return _loaded

        # libera o modelo anterior antes de carregar outro
        if _loaded is not None:
            log(f"Descarregando modelo anterior ({_loaded.model_id})…")
            was_gpu = _loaded.device == "cuda"
            _loaded = None
            import gc
            gc.collect()
            if was_gpu and not want_gpu:
                gpu_lease.release("whisper")

        if want_gpu:
            gpu = _try_gpu(repo, model_id, log, retries=GPU_OOM_RETRIES)
            if gpu:
                _loaded = gpu
                return _loaded

        try:
            log(f"Carregando {model_id} em cpu (int8)…")
            model = WhisperModel(repo, device="cpu", compute_type="int8")
            _loaded = LoadedModel(model_id, "cpu", "int8", model)
            log("Modelo pronto em cpu." + (" ⚠ GPU indisponível — vai ser bem mais lento."
                                            if want_gpu else ""))
            return _loaded
        except Exception as exc:  # pragma: no cover
            last_err = exc
        raise RuntimeError(f"Não foi possível carregar o modelo: {last_err}")


# ----------------------------------------------------------------------------
# Transcrição — gerador que entrega cada trecho assim que é decodificado.
# ----------------------------------------------------------------------------
def _fmt_ts(seconds: float) -> str:
    if seconds < 0:
        seconds = 0
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+")


def to_lines(text: str) -> str:
    """Reescreve o texto com uma frase por linha, em vez de texto corrido.

    Idempotente: reaplicar sobre um texto já quebrado devolve as mesmas linhas.
    """
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return ""
    parts = _SENTENCE_SPLIT.split(text)
    return "\n".join(p.strip() for p in parts if p.strip())


def build_srt(segments: list[dict]) -> str:
    out = []
    for i, seg in enumerate(segments, 1):
        out.append(str(i))
        out.append(f"{_fmt_ts(seg['start'])} --> {_fmt_ts(seg['end'])}")
        out.append(seg["text"].strip())
        out.append("")
    return "\n".join(out)


def transcribe(audio_path: str, model_id: str, language: str | None,
               task: str, log=lambda *_: None):
    """Gera eventos (dict) do progresso da transcrição.

    Eventos: {"type": "start"|"segment"|"log", ...}. O chamador monta o SSE.
    """
    log("Lendo o áudio…")
    audio = load_audio(audio_path)
    duration_fallback = round(len(audio) / SAMPLE_RATE, 2)

    lang = None if (not language or language == "auto") else language

    # Carrega o modelo e inicia a transcrição puxando o 1º trecho (é aí que o
    # trabalho na GPU dispara). Se a GPU falhar por contexto inválido — por
    # ex. o driver foi recarregado por outro app enquanto o container rodava —
    # descarrega e refaz na CPU, sem derrubar a transcrição.
    prefer_cpu = False
    for attempt in range(2):
        lm = load_model(model_id, log=log, prefer_cpu=prefer_cpu)
        try:
            segments, info = lm.model.transcribe(
                audio,
                language=lang,
                task=task,
                vad_filter=True,
                beam_size=5,
            )
            seg_iter = iter(segments)
            first_seg = next(seg_iter, None)
            break
        except Exception as exc:
            if attempt == 0 and lm.device == "cuda" and _is_cuda_error(exc):
                log(f"Erro de GPU ({str(exc)[:80]}). Recarregando na CPU…")
                unload_model()
                prefer_cpu = True
                continue
            raise

    all_segments = itertools.chain(
        [] if first_seg is None else [first_seg], seg_iter
    )
    duration = float(getattr(info, "duration", 0) or 0) or duration_fallback
    detected = getattr(info, "language", None)
    yield {
        "type": "start",
        "duration": round(duration, 2),
        "language": detected,
        "language_prob": round(float(getattr(info, "language_probability", 0) or 0), 3),
        "device": lm.device,
        "compute_type": lm.compute_type,
        "model": model_id,
    }

    started = time.time()
    collected: list[dict] = []
    for seg in all_segments:
        item = {"start": float(seg.start), "end": float(seg.end),
                "text": seg.text}
        collected.append(item)
        elapsed = time.time() - started
        processed = max(item["end"], 0.001)
        if duration > 0:
            progress = min(processed / duration, 0.999)
            speed = processed / elapsed if elapsed > 0 else 0
            remaining = (duration - processed) / speed if speed > 0 else 0
        else:
            progress = 0.0
            remaining = 0.0
        yield {
            "type": "segment",
            "start": item["start"],
            "end": item["end"],
            "text": item["text"],
            "progress": round(progress, 4),
            "elapsed": round(elapsed, 1),
            "eta": round(remaining, 1),
        }

    elapsed = time.time() - started
    text = "".join(s["text"] for s in collected).strip()
    yield {
        "type": "done",
        "text": text,
        "srt": build_srt(collected),
        "segments": collected,
        "elapsed": round(elapsed, 1),
        "duration": round(duration, 2),
        "speed": round(duration / elapsed, 2) if elapsed > 0 else 0,
    }
