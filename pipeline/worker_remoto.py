"""Worker remoto: processa a fila pela API do coordenador, sem acesso ao Postgres.

Pede uma edição ao coordenador, baixa o PDF direto da origem, extrai e segmenta aqui, devolve
diário + atos e apaga o PDF e o texto intermediário. Pode rodar em qualquer máquina que alcance o
coordenador (mesma rede ou pelo túnel HTTPS da Cloudflare).

Configuração por variáveis de ambiente (ou argumentos):
  DIARIOS_COORDENADOR  URL do coordenador, ex.: http://zorua.local:8765 ou https://diarios.seudominio.com.br
  DIARIOS_TOKEN        token criado no servidor com `python3 -m pipeline.coordenador token criar <nome>`

Uso:
  python3 -m pipeline.worker_remoto --processos 8
  python3 -m pipeline.worker_remoto --processos 2 --limite 10     # teste
"""

from __future__ import annotations

import os

os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # 1 thread de OCR por processo (ver lote.py)

import argparse  # noqa: E402
import gzip  # noqa: E402
import json  # noqa: E402
import multiprocessing as mp  # noqa: E402
import socket  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

from .lote import PDFS, limpa_temporarios, processa_edicao, versao_extrator  # noqa: E402

HOST = os.environ.get("DIARIOS_HOST") or socket.gethostname().split(".")[0]


class ReservaPerdida(Exception):
    pass


class Api:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.token = token

    def post(self, rota: str, corpo: dict, tentativas: int = 6) -> tuple[int, dict]:
        dados = json.dumps(corpo, ensure_ascii=False).encode()
        cab = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
               "Accept-Encoding": "gzip", "User-Agent": "diarios-worker/1"}
        if len(dados) > 4096:
            dados = gzip.compress(dados, 6)
            cab["Content-Encoding"] = "gzip"
        ultimo = None
        for i in range(tentativas):
            try:
                req = urllib.request.Request(f"{self.url}/v1/{rota}", data=dados, headers=cab, method="POST")
                with urllib.request.urlopen(req, timeout=300) as r:
                    bruto = r.read()
                    if r.headers.get("Content-Encoding") == "gzip":
                        bruto = gzip.decompress(bruto)
                    return r.status, (json.loads(bruto) if bruto else {})
            except urllib.error.HTTPError as e:
                corpo_erro = e.read()
                try:
                    corpo_erro = json.loads(corpo_erro)
                except ValueError:
                    corpo_erro = {"erro": corpo_erro[:300].decode(errors="replace")}
                if e.code < 500:
                    return e.code, corpo_erro
                ultimo = f"HTTP {e.code}: {corpo_erro}"
            except Exception as e:  # noqa: BLE001  (rede caiu, coordenador reiniciando...)
                ultimo = e
            time.sleep(min(60, 2 ** i))
        raise RuntimeError(f"coordenador inacessível em {self.url}: {ultimo}")


def processo(num: int, args, sessao: str, cota: mp.Value) -> None:
    api = Api(args.coordenador, args.token)
    while True:
        with cota.get_lock():
            if args.limite and cota.value >= args.limite:
                return
            cota.value += 1
        try:
            st, r = api.post("reservar", {"sessao": sessao, "processo": os.getpid()})
        except RuntimeError as e:
            print(f"[p{num}] {e}; nova tentativa em 60 s", flush=True)
            st, r = 0, {}
        if st != 200:
            with cota.get_lock():
                cota.value -= 1
            if st == 204 and not args.continuo:
                return
            if st in (401, 403):
                print(f"[p{num}] recusado pelo coordenador: {r}", flush=True)
                return
            time.sleep(60)
            continue
        ed = r["edicao"]
        dono = ed["worker"]
        try:
            def ao_baixar(info):
                st, rr = api.post("renovar", {"id": ed["id"], "dono": dono, "download": info})
                if st == 409:
                    raise ReservaPerdida(rr.get("erro"))
            diario, atos, info = processa_edicao(ed, args.tempo_limite, ao_baixar)
            t0 = time.time()
            st, rr = api.post("concluir", {"id": ed["id"], "dono": dono, "diario": diario, "atos": atos})
            if st == 409:
                raise ReservaPerdida(rr.get("erro"))
            if st != 200:
                raise RuntimeError(f"coordenador recusou o resultado: HTTP {st} {rr}")
            print(f"[p{num}] ok   {ed['arquivo'][:48]:48} pág={diario['n_paginas']:4} atos={diario['n_atos']:4} "
                  f"down={info['seg_download']:.1f}s proc={diario['segundos']}s envio={time.time() - t0:.1f}s",
                  flush=True)
        except ReservaPerdida as e:
            print(f"[p{num}] reserva perdida, resultado descartado: {ed['arquivo']} ({e})", flush=True)
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"[:500]
            print(f"[p{num}] ERRO {ed['arquivo'][:48]:48} {msg}", flush=True)
            try:
                api.post("falhar", {"id": ed["id"], "dono": dono,
                                    "erro": msg + "\n" + traceback.format_exc()[-1500:]})
            except RuntimeError:
                pass  # a reserva vence sozinha e a edição volta para a fila
        finally:
            limpa_temporarios(ed)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--coordenador", default=os.environ.get("DIARIOS_COORDENADOR"))
    ap.add_argument("--token", default=os.environ.get("DIARIOS_TOKEN"))
    ap.add_argument("--processos", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--limite", type=int, default=0, help="máximo de edições (0 = sem limite)")
    ap.add_argument("--continuo", action="store_true", help="fila vazia: espera e tenta de novo, sem sair")
    args = ap.parse_args()
    if not args.coordenador or not args.token:
        ap.error("defina DIARIOS_COORDENADOR e DIARIOS_TOKEN (ou --coordenador e --token)")

    api = Api(args.coordenador, args.token)
    st, r = api.post("ola", {"host": HOST, "pid": os.getpid(), "processos": args.processos,
                             "versao": versao_extrator()})
    if st != 200:
        raise SystemExit(f"coordenador recusou: HTTP {st} {r}")
    sessao = r["sessao"]
    args.tempo_limite = r["tempo_limite"]
    print(f"conectado a {args.coordenador} como {sessao}; {args.processos} processos", flush=True)
    for f in PDFS.glob("*"):  # restos de uma execução que morreu
        if time.time() - f.stat().st_mtime > 2 * args.tempo_limite:
            f.unlink(missing_ok=True)

    fim = threading.Event()

    def batimento():
        while not fim.wait(30):
            try:
                api.post("batimento", {"sessao": sessao}, tentativas=1)
            except RuntimeError:
                pass
    threading.Thread(target=batimento, daemon=True).start()

    cota = mp.Value("i", 0)
    procs = [mp.Process(target=processo, args=(i, args, sessao, cota)) for i in range(args.processos)]
    for p in procs:
        p.start()
    try:
        for p in procs:
            p.join()
    finally:
        fim.set()
        try:
            api.post("tchau", {"sessao": sessao}, tentativas=1)
        except RuntimeError:
            pass


if __name__ == "__main__":
    main()
