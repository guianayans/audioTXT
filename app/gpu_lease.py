"""Reserva da GPU junto ao SYNAPSE (outro app do servidor que usa a mesma placa).

Antes de carregar um modelo na GPU, o audioTXT pede a placa ao "porteiro" do
SYNAPSE (POST /api/gpu/reserve). O SYNAPSE termina o que estiver gerando,
descarrega o modelo dele e segura os próximos pedidos numa fila até o audioTXT
liberar. A reserva é renovada a cada RENEW_S enquanto houver modelo nosso na
GPU (Whisper e/ou resumo) e liberada quando o último sai. Se o audioTXT cair,
a reserva expira sozinha no SYNAPSE (TTL_S).

Desligado quando AUDIOTXT_GPU_BROKER_URL não está definido. Falhas de rede
nunca bloqueiam a transcrição: sem resposta, seguimos como antes.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

URL = os.environ.get("AUDIOTXT_GPU_BROKER_URL", "").strip()  # ex.: https://synapse…/api/gpu/reserve
TOKEN = os.environ.get("AUDIOTXT_GPU_BROKER_TOKEN", "").strip()
OWNER = "audiotxt"
TTL_S = 90
RENEW_S = 30
WAIT_S = float(os.environ.get("AUDIOTXT_GPU_BROKER_WAIT_S", "300"))

_holders: set[str] = set()
_lock = threading.Lock()
_renewer: threading.Thread | None = None
_last_state: dict = {}


def enabled() -> bool:
    return bool(URL and TOKEN)


def _call(method: str) -> dict | None:
    url = URL if method == "POST" else f"{URL}?owner={OWNER}"
    data = json.dumps({"owner": OWNER, "ttl_s": TTL_S}).encode() if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
        "User-Agent": "audiotxt-gpu-lease"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        print(f"[audiotxt] reserva de GPU: HTTP {exc.code}", flush=True)
    except Exception as exc:
        print(f"[audiotxt] reserva de GPU indisponível: {exc}", flush=True)
    return None


def _renew_loop():
    global _renewer
    while True:
        time.sleep(RENEW_S)
        with _lock:
            if not _holders:
                _renewer = None
                return
        st = _call("POST")
        if st:
            _last_state.update(st)


def acquire(holder: str, log=lambda *_: None, free_enough=None) -> bool:
    """Reserva a GPU para `holder` e espera o SYNAPSE liberar a VRAM.

    Devolve True quando pode carregar (ou quando a reserva está desligada /
    inacessível — aí seguimos como antes). False só se o SYNAPSE não liberou
    dentro de WAIT_S.
    """
    global _renewer
    if not enabled():
        return True
    with _lock:
        _holders.add(holder)
        if _renewer is None:
            _renewer = threading.Thread(target=_renew_loop, name="gpu-lease", daemon=True)
            _renewer.start()
    deadline = time.time() + WAIT_S
    told = False
    while True:
        st = _call("POST")
        if st is None:
            return True  # porteiro fora do ar: não trava a transcrição
        _last_state.update(st)
        if st.get("ready"):
            if told:
                log("GPU liberada pelo Synapse ✓")
            return True
        # a reserva já está valendo (o SYNAPSE não carrega mais nada); se a VRAM
        # livre medida aqui já basta, não precisa esperar a confirmação dele
        if not st.get("inflight") and free_enough is not None:
            try:
                if free_enough():
                    return True
            except Exception:
                pass
        if not told:
            n = st.get("inflight") or 0
            log("Pedindo a GPU ao Synapse — aguardando ele terminar"
                + (f" {n} geração(ões) em andamento" if n else " e descarregar o modelo") + "…")
            told = True
        if time.time() > deadline:
            log("O Synapse não liberou a GPU a tempo.")
            return False
        time.sleep(3)


def release(holder: str) -> None:
    """Libera a parte de `holder`; quando ninguém mais usa a GPU, devolve ao SYNAPSE."""
    if not enabled():
        return
    with _lock:
        if holder not in _holders:
            return
        _holders.discard(holder)
        last = not _holders
    if last:
        threading.Thread(target=_release_later, daemon=True).start()


def _release_later():
    # folga: o resumo costuma pegar a GPU logo depois que o Whisper solta (e
    # vice-versa) — não devolve ao SYNAPSE se alguém reservou de novo.
    time.sleep(2)
    with _lock:
        if _holders:
            return
    _call("DELETE")


def holding() -> bool:
    return bool(_holders)
